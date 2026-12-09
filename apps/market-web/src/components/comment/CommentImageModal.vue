<script setup lang="ts">
import { onBeforeUnmount, shallowRef, useTemplateRef, watch } from "vue";
import { NButton, NIcon, NInput, NModal, NTabPane, NTabs } from "naive-ui";
import { CloudUploadOutline, ImageOutline, TrashOutline } from "@vicons/ionicons5";
import { usePluginStore } from "@/stores/plugins";
import { isDescriptiveImageAlt } from "@/utils/announcement";
import {
  COMMENT_IMAGE_ACCEPT,
  COMMENT_IMAGE_MAX_BYTES,
  buildMarkdownImage,
  isAllowedCommentImageUrl,
} from "@/utils/commentMarkdown";

const ALLOWED_IMAGE_TYPES = new Set(["image/png", "image/jpeg", "image/webp"]);
const ALLOWED_IMAGE_EXT = /\.(png|jpe?g|webp)$/i;

const show = defineModel<boolean>("show", { default: false });

const emit = defineEmits<{
  insert: [markdown: string];
}>();

const store = usePluginStore();
const fileInputRef = useTemplateRef<HTMLInputElement>("fileInputRef");

const activeTab = shallowRef<"upload" | "url">("upload");
const altText = shallowRef("");
const externalUrl = shallowRef("");
const errorMessage = shallowRef("");
const uploading = shallowRef(false);
const selectedFile = shallowRef<File | null>(null);
const previewUrl = shallowRef("");
const isDragging = shallowRef(false);
const modalStyle = { width: "min(520px, calc(100vw - 24px))" };

function revokePreview(): void {
  if (previewUrl.value && typeof URL.revokeObjectURL === "function") {
    URL.revokeObjectURL(previewUrl.value);
  }
  previewUrl.value = "";
}

function clearSelectedFile(): void {
  selectedFile.value = null;
  revokePreview();
  if (fileInputRef.value) {
    fileInputRef.value.value = "";
  }
}

watch(show, (open) => {
  if (open) {
    activeTab.value = "upload";
    altText.value = "";
    externalUrl.value = "";
    errorMessage.value = "";
    uploading.value = false;
    isDragging.value = false;
    clearSelectedFile();
    return;
  }
  clearSelectedFile();
});

onBeforeUnmount(() => {
  revokePreview();
});

function isSupportedImageFile(file: File): boolean {
  if (file.type) {
    return ALLOWED_IMAGE_TYPES.has(file.type.toLowerCase());
  }
  return ALLOWED_IMAGE_EXT.test(file.name);
}

function formatFileSize(bytes: number): string {
  if (bytes < 1024 * 1024) {
    return `${Math.max(1, Math.round(bytes / 1024))} KB`;
  }
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
}

function selectFile(file: File | null): void {
  errorMessage.value = "";
  if (!file) return;
  if (!isSupportedImageFile(file)) {
    errorMessage.value = "仅支持 PNG、JPEG 或 WebP 图片";
    return;
  }
  if (file.size > COMMENT_IMAGE_MAX_BYTES) {
    errorMessage.value = "图片不能超过 5 MB";
    return;
  }
  clearSelectedFile();
  selectedFile.value = file;
  if (typeof URL.createObjectURL === "function") {
    previewUrl.value = URL.createObjectURL(file);
  }
}

function handleFileInputChange(event: Event): void {
  const input = event.target as HTMLInputElement;
  const file = input.files?.[0] ?? null;
  selectFile(file);
  input.value = "";
}

function handleDrop(event: DragEvent): void {
  isDragging.value = false;
  if (uploading.value) return;
  const file = event.dataTransfer?.files?.[0] ?? null;
  selectFile(file);
}

function triggerFilePicker(): void {
  if (!uploading.value) {
    fileInputRef.value?.click();
  }
}

async function handleConfirm(): Promise<void> {
  if (uploading.value) return;
  errorMessage.value = "";

  if (!isDescriptiveImageAlt(altText.value)) {
    errorMessage.value = "请填写至少 2 个字的描述性图片说明，避免只填“图片”或“截图”";
    return;
  }

  if (activeTab.value === "upload") {
    const file = selectedFile.value;
    if (!file) {
      errorMessage.value = "请先选择要上传的图片";
      return;
    }
    uploading.value = true;
    try {
      const uploaded = await store.uploadCommentImage(file);
      emit("insert", buildMarkdownImage(altText.value, uploaded.url));
      show.value = false;
    } catch (error) {
      errorMessage.value = error instanceof Error ? error.message : "上传图片失败";
    } finally {
      uploading.value = false;
    }
    return;
  }

  const trimmedUrl = externalUrl.value.trim();
  if (!isAllowedCommentImageUrl(trimmedUrl)) {
    errorMessage.value = "请输入有效的 HTTPS 图片链接";
    return;
  }
  emit("insert", buildMarkdownImage(altText.value, trimmedUrl));
  show.value = false;
}

function handleCancel(): void {
  if (!uploading.value) {
    show.value = false;
  }
}

function handleModalKeydown(event: KeyboardEvent): void {
  if (event.key !== "Enter") return;
  const target = event.target as HTMLElement | null;
  if (event.ctrlKey || event.metaKey || target?.tagName === "INPUT") {
    event.preventDefault();
    event.stopPropagation();
    void handleConfirm();
  }
}
</script>

<template>
  <NModal
    v-model:show="show"
    preset="card"
    title="插入图片"
    :bordered="false"
    :auto-focus="false"
    :mask-closable="!uploading"
    :closable="!uploading"
    :style="modalStyle"
    class="comment-image-modal"
  >
    <div class="comment-image-modal-body" @keydown="handleModalKeydown">
      <NTabs v-model:value="activeTab" type="segment" animated>
        <NTabPane name="upload" tab="本地上传">
          <input
            ref="fileInputRef"
            type="file"
            :accept="COMMENT_IMAGE_ACCEPT"
            class="comment-image-file-input"
            data-testid="image-file-input"
            @change="handleFileInputChange"
          />

          <div
            v-if="!selectedFile"
            class="comment-image-dropzone"
            :class="{ 'is-dragging': isDragging }"
            role="button"
            tabindex="0"
            data-testid="image-dropzone"
            @click="triggerFilePicker"
            @keydown.enter.prevent="triggerFilePicker"
            @keydown.space.prevent="triggerFilePicker"
            @dragover.prevent="isDragging = true"
            @dragleave="isDragging = false"
            @drop.prevent="handleDrop"
          >
            <NIcon size="28" class="comment-image-dropzone-icon">
              <CloudUploadOutline />
            </NIcon>
            <span class="comment-image-dropzone-title">点击或拖拽图片到此处上传</span>
            <span class="comment-image-dropzone-desc">
              支持 PNG、JPEG、WebP，单张不超过 5 MB（与头像大小限制一致）
            </span>
          </div>

          <div v-else class="comment-image-preview-card" data-testid="image-preview-card">
            <img
              v-if="previewUrl"
              :src="previewUrl"
              alt="待上传评论图片预览"
              class="comment-image-preview-thumb"
            />
            <div v-else class="comment-image-preview-fallback">
              <NIcon size="24"><ImageOutline /></NIcon>
            </div>
            <div class="comment-image-preview-meta">
              <span class="comment-image-preview-name">{{ selectedFile.name }}</span>
              <span class="comment-image-preview-size">{{
                formatFileSize(selectedFile.size)
              }}</span>
            </div>
            <div class="comment-image-preview-actions">
              <NButton size="tiny" secondary :disabled="uploading" @click="triggerFilePicker">
                更换
              </NButton>
              <NButton
                size="tiny"
                quaternary
                type="error"
                :disabled="uploading"
                aria-label="移除已选图片"
                @click="clearSelectedFile"
              >
                <template #icon>
                  <NIcon><TrashOutline /></NIcon>
                </template>
              </NButton>
            </div>
          </div>
        </NTabPane>

        <NTabPane name="url" tab="外链地址">
          <label class="comment-modal-field">
            <span class="comment-modal-label">图片地址</span>
            <NInput
              v-model:value="externalUrl"
              placeholder="https://example.com/screenshot.png"
              data-testid="image-url-input"
            />
          </label>
          <p class="comment-modal-hint comment-image-url-hint">
            仅支持不含账号信息的 HTTPS 图片链接。
          </p>
        </NTabPane>
      </NTabs>

      <label class="comment-modal-field">
        <span class="comment-modal-label">图片说明（Alt 文本）</span>
        <NInput
          v-model:value="altText"
          placeholder="例如：插件配置页运行效果截图"
          :disabled="uploading"
          data-testid="image-alt-input"
        />
      </label>

      <p class="comment-modal-hint">
        请填写能说明图片内容的 Alt 描述，留空或通用词会在渲染时被过滤。
      </p>
      <p v-if="errorMessage" class="comment-modal-error" role="alert" data-testid="image-error">
        {{ errorMessage }}
      </p>
    </div>

    <template #footer>
      <div class="comment-modal-footer">
        <NButton :disabled="uploading" data-testid="image-cancel" @click="handleCancel"
          >取消</NButton
        >
        <NButton
          type="primary"
          :loading="uploading"
          data-testid="image-confirm"
          @click="handleConfirm"
        >
          {{ activeTab === "upload" ? "上传并插入" : "插入图片" }}
        </NButton>
      </div>
    </template>
  </NModal>
</template>

<style scoped>
.comment-image-modal-body {
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.comment-image-file-input {
  display: none;
}

.comment-image-dropzone {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 6px;
  padding: 24px 16px;
  border: 1.5px dashed var(--border-base);
  border-radius: 10px;
  background: var(--bg-hover);
  cursor: pointer;
  text-align: center;
  transition:
    border-color 0.2s ease,
    background-color 0.2s ease;
}

.comment-image-dropzone:hover,
.comment-image-dropzone.is-dragging {
  border-color: var(--primary-color);
  background: color-mix(in srgb, var(--primary-color) 6%, var(--bg-hover));
}

.comment-image-dropzone-icon {
  color: var(--primary-color);
}

.comment-image-dropzone-title {
  font-size: 13px;
  font-weight: 600;
  color: var(--text-primary);
}

.comment-image-dropzone-desc {
  font-size: 12px;
  color: var(--text-tertiary);
}

.comment-image-preview-card {
  display: flex;
  align-items: center;
  gap: 12px;
  padding: 10px 12px;
  border: 1px solid var(--border-base);
  border-radius: 10px;
  background: var(--bg-hover);
}

.comment-image-preview-thumb,
.comment-image-preview-fallback {
  width: 56px;
  height: 56px;
  flex-shrink: 0;
  border-radius: 8px;
  border: 1px solid var(--border-base);
  background: var(--bg-card);
}

.comment-image-preview-thumb {
  object-fit: cover;
}

.comment-image-preview-fallback {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  color: var(--text-tertiary);
}

.comment-image-preview-meta {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.comment-image-preview-name {
  font-size: 13px;
  font-weight: 600;
  color: var(--text-primary);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.comment-image-preview-size {
  font-size: 12px;
  color: var(--text-tertiary);
}

.comment-image-preview-actions {
  display: inline-flex;
  align-items: center;
  gap: 4px;
}

.comment-image-url-hint {
  margin-top: 6px;
}

.comment-modal-field {
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.comment-modal-label {
  font-size: 13px;
  font-weight: 600;
  color: var(--text-primary);
}

.comment-modal-hint {
  margin: 0;
  font-size: 12px;
  color: var(--text-tertiary);
}

.comment-modal-error {
  margin: 0;
  font-size: 12px;
  color: #dc2626;
}

.comment-modal-footer {
  display: flex;
  justify-content: flex-end;
  gap: 8px;
}
</style>
