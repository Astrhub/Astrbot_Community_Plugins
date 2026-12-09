<script setup lang="ts">
import { computed, defineAsyncComponent, onBeforeUnmount, shallowRef } from "vue";
import { storeToRefs } from "pinia";
import { NAlert, NButton, NEmpty, NIcon, useMessage } from "naive-ui";
import {
  ChatbubbleEllipsesOutline,
  CheckmarkCircleOutline,
  CloseOutline,
  LogoMarkdown,
  SendOutline,
  ShieldCheckmarkOutline,
  ThumbsUp,
  ThumbsUpOutline,
  TrashOutline,
} from "@vicons/ionicons5";
import CommentAvatar from "./comment/CommentAvatar.vue";
import { usePluginStore } from "@/stores/plugins";
import type { Comment } from "@/types";

export interface CommentSubmitPayload {
  body: string;
  parent_id: Comment["id"] | null;
  done?: () => void;
  fail?: () => void;
}

const CommentMarkdownEditor = defineAsyncComponent(
  () => import("./comment/CommentMarkdownEditor.vue"),
);
const CommentMarkdownPreview = defineAsyncComponent(
  () => import("./comment/CommentMarkdownPreview.vue"),
);

const {
  comments = [],
  commentsEnabled = true,
  likesEnabled = true,
} = defineProps<{
  comments?: Comment[];
  commentsEnabled?: boolean;
  likesEnabled?: boolean;
}>();

const emit = defineEmits<{
  submit: [payload: CommentSubmitPayload];
  delete: [comment: Comment];
  like: [payload: { comment: Comment; liked: boolean }];
}>();

const store = usePluginStore();
const { currentUser } = storeToRefs(store);
const message = useMessage();

const draft = shallowRef("");
const replyDraft = shallowRef("");
const replyingTo = shallowRef<Comment["id"] | "">("");
const submitting = shallowRef(false);
let submitResetTimer: ReturnType<typeof window.setTimeout> | null = null;

const rootComments = computed(() => comments.filter((comment) => !comment.parent_id));
const repliesByParent = computed(() => {
  const groups: Record<string, Comment[]> = {};
  for (const comment of comments) {
    if (!comment.parent_id) continue;
    const key = String(comment.parent_id);
    groups[key] ||= [];
    groups[key].push(comment);
  }
  return groups;
});

const currentUserDisplay = computed(
  () =>
    currentUser.value?.public_username ||
    currentUser.value?.github_login ||
    currentUser.value?.github_name ||
    currentUser.value?.internal_username ||
    "访客",
);
const currentUserHandle = computed(() =>
  String(currentUser.value?.public_username || currentUser.value?.github_login || "").trim(),
);
const currentUserAvatar = computed(() =>
  String(
    currentUser.value?.effective_avatar_url ||
      currentUser.value?.avatar_url ||
      currentUser.value?.avatar ||
      "",
  ).trim(),
);

onBeforeUnmount(() => {
  clearSubmitResetTimer();
});

function clearSubmitResetTimer(): void {
  if (submitResetTimer !== null) {
    window.clearTimeout(submitResetTimer);
    submitResetTimer = null;
  }
}

function displayUser(comment: Comment): string {
  return (
    comment.public_username ||
    comment.github_login ||
    comment.github_name ||
    (comment.user_id ? String(comment.user_id) : "") ||
    "用户"
  );
}

function authorHandle(comment: Comment): string {
  return String(comment.public_username || comment.github_login || "").trim();
}

function commentReplies(commentId: Comment["id"]): Comment[] {
  return repliesByParent.value[String(commentId)] || [];
}

function formatFullTime(value?: string): string {
  if (!value) return "";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  return date.toLocaleString("zh-CN", { hour12: false });
}

function formatRelativeTime(value?: string): string {
  if (!value) return "";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  const diffSeconds = Math.floor((Date.now() - date.getTime()) / 1000);
  if (diffSeconds < 60) return "刚刚";
  const diffMinutes = Math.floor(diffSeconds / 60);
  if (diffMinutes < 60) return `${diffMinutes} 分钟前`;
  const diffHours = Math.floor(diffMinutes / 60);
  if (diffHours < 24) return `${diffHours} 小时前`;
  const diffDays = Math.floor(diffHours / 24);
  if (diffDays < 7) return `${diffDays} 天前`;
  return date.toLocaleString("zh-CN", {
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  });
}

function toggleReply(commentId: Comment["id"]): void {
  replyingTo.value = replyingTo.value === commentId ? "" : commentId;
  replyDraft.value = "";
}

function cancelReply(): void {
  replyingTo.value = "";
  replyDraft.value = "";
}

function toggleLike(comment: Comment): void {
  emit("like", {
    comment,
    liked: !comment.liked,
  });
}

function deleteComment(comment: Comment): void {
  emit("delete", comment);
}

function submitComment(parentId: Comment["id"] | null): void {
  if (submitting.value) return;
  const body = (parentId !== null ? replyDraft.value : draft.value).trim();
  if (!body) {
    message.warning("请输入内容");
    return;
  }
  submitting.value = true;
  clearSubmitResetTimer();
  submitResetTimer = window.setTimeout(() => {
    submitting.value = false;
    submitResetTimer = null;
  }, 10_000);

  emit("submit", {
    body,
    parent_id: parentId,
    done: () => {
      clearSubmitResetTimer();
      if (parentId !== null) {
        cancelReply();
      } else {
        draft.value = "";
      }
      submitting.value = false;
    },
    fail: () => {
      clearSubmitResetTimer();
      submitting.value = false;
    },
  });
}
</script>

<template>
  <section class="plugin-comments" aria-label="插件评论区">
    <header class="comments-header">
      <div class="comments-header__title">
        <n-icon size="19" class="comments-header__icon">
          <chatbubble-ellipses-outline />
        </n-icon>
        <h3>评价</h3>
        <span class="comments-count-pill">{{ comments.length }} 条</span>
      </div>
      <span class="markdown-support-pill">
        <n-icon size="15"><logo-markdown /></n-icon>
        支持 Markdown
      </span>
    </header>

    <n-alert v-if="!commentsEnabled" type="warning" :bordered="false">
      当前站点已关闭评论。
    </n-alert>

    <div v-else class="comment-composer">
      <div class="comment-composer__author">
        <comment-avatar
          :avatar-url="currentUserAvatar"
          :username="currentUserHandle"
          :display-name="currentUserDisplay"
          :size="30"
          :is-current-user="Boolean(currentUser)"
          :linkable="Boolean(currentUserHandle)"
        />
        <span class="comment-composer__name">{{ currentUserDisplay }}</span>
        <span v-if="!currentUser" class="comment-composer__guest-tip">
          登录后可发表评价与点赞
        </span>
      </div>

      <div class="comment-editor-slot">
        <comment-markdown-editor
          v-model="draft"
          editor-id="plugin-comment-composer"
          placeholder="写下你的使用体验、问题或建议（支持 Markdown 与带描述的 HTTPS 图片）"
          :disabled="submitting"
          @submit="submitComment(null)"
        />
      </div>

      <div class="comment-composer__footer">
        <span class="composer-shortcut-hint"
          >Ctrl / ⌘ + Enter 发布 · 支持代码块与带描述的 HTTPS 图片</span
        >
        <n-button
          type="primary"
          size="small"
          :loading="submitting"
          :disabled="!draft.trim()"
          @click="submitComment(null)"
        >
          <template #icon>
            <n-icon><send-outline /></n-icon>
          </template>
          发布评价
        </n-button>
      </div>
    </div>

    <n-empty
      v-if="comments.length === 0"
      class="comment-empty"
      description="还没有评价，来发表第一条吧"
    />

    <div v-else class="comment-list">
      <article v-for="comment in rootComments" :key="comment.id" class="comment-card">
        <div class="comment-row">
          <comment-avatar
            :avatar-url="comment.avatar_url"
            :username="authorHandle(comment)"
            :display-name="displayUser(comment)"
            :size="38"
          />

          <div class="comment-main">
            <div class="comment-meta">
              <div class="comment-user">
                <router-link
                  v-if="authorHandle(comment)"
                  :to="`/author/${encodeURIComponent(authorHandle(comment))}`"
                  class="comment-author-link"
                >
                  {{ displayUser(comment) }}
                </router-link>
                <span v-else class="comment-author-name">{{ displayUser(comment) }}</span>

                <span v-if="comment.is_admin" class="comment-badge comment-badge--admin">
                  <n-icon size="12"><shield-checkmark-outline /></n-icon>
                  管理
                </span>
                <span v-if="comment.is_plugin_author" class="comment-badge comment-badge--author">
                  <n-icon size="12"><checkmark-circle-outline /></n-icon>
                  作者
                </span>
                <span class="comment-floor">#{{ comment.floor || "-" }}</span>
              </div>

              <time
                v-if="comment.created_at"
                class="comment-time"
                :datetime="comment.created_at"
                :title="formatFullTime(comment.created_at)"
              >
                {{ formatRelativeTime(comment.created_at) }}
              </time>
            </div>

            <div class="comment-body-wrap">
              <comment-markdown-preview
                :content="comment.body"
                :editor-id="`plugin-comment-preview-${comment.id}`"
              />
            </div>

            <div class="comment-actions">
              <div class="comment-actions__left">
                <button
                  v-if="likesEnabled"
                  type="button"
                  class="action-pill action-pill--like"
                  :class="{ 'is-liked': Boolean(comment.liked) }"
                  :aria-pressed="Boolean(comment.liked)"
                  @click="toggleLike(comment)"
                >
                  <n-icon size="14">
                    <thumbs-up v-if="comment.liked" />
                    <thumbs-up-outline v-else />
                  </n-icon>
                  <span>{{ comment.liked ? "已赞" : "点赞" }}</span>
                  <span class="action-pill__count">{{ comment.likes || 0 }}</span>
                </button>

                <button
                  type="button"
                  class="action-pill"
                  :class="{ 'is-active': replyingTo === comment.id }"
                  :disabled="!commentsEnabled"
                  @click="toggleReply(comment.id)"
                >
                  <n-icon size="14"><chatbubble-ellipses-outline /></n-icon>
                  <span>{{ replyingTo === comment.id ? "收起回复" : "回复" }}</span>
                  <span v-if="commentReplies(comment.id).length" class="action-pill__count">
                    {{ commentReplies(comment.id).length }}
                  </span>
                </button>
              </div>

              <button
                v-if="comment.can_delete"
                type="button"
                class="action-pill action-pill--danger"
                @click="deleteComment(comment)"
              >
                <n-icon size="14"><trash-outline /></n-icon>
                <span>删除</span>
              </button>
            </div>

            <div v-if="replyingTo === comment.id" class="reply-composer">
              <div class="reply-composer__header">
                <span>回复 @{{ displayUser(comment) }}</span>
                <button
                  type="button"
                  class="reply-close-btn"
                  aria-label="关闭回复框"
                  @click="cancelReply"
                >
                  <n-icon size="15"><close-outline /></n-icon>
                </button>
              </div>
              <div class="comment-editor-slot comment-editor-slot--compact">
                <comment-markdown-editor
                  v-model="replyDraft"
                  :editor-id="`plugin-comment-reply-${comment.id}`"
                  compact
                  :placeholder="`回复 ${displayUser(comment)}（支持 Markdown）`"
                  :disabled="submitting"
                  @submit="submitComment(comment.id)"
                />
              </div>
              <div class="reply-composer__actions">
                <n-button size="small" tertiary @click="cancelReply">取消</n-button>
                <n-button
                  type="primary"
                  size="small"
                  :loading="submitting"
                  :disabled="!replyDraft.trim()"
                  @click="submitComment(comment.id)"
                >
                  <template #icon>
                    <n-icon><send-outline /></n-icon>
                  </template>
                  发布回复
                </n-button>
              </div>
            </div>

            <div v-if="commentReplies(comment.id).length" class="reply-thread">
              <article
                v-for="reply in commentReplies(comment.id)"
                :key="reply.id"
                class="reply-item"
              >
                <comment-avatar
                  :avatar-url="reply.avatar_url"
                  :username="authorHandle(reply)"
                  :display-name="displayUser(reply)"
                  :size="28"
                />

                <div class="reply-main">
                  <div class="comment-meta">
                    <div class="comment-user">
                      <router-link
                        v-if="authorHandle(reply)"
                        :to="`/author/${encodeURIComponent(authorHandle(reply))}`"
                        class="comment-author-link"
                      >
                        {{ displayUser(reply) }}
                      </router-link>
                      <span v-else class="comment-author-name">{{ displayUser(reply) }}</span>

                      <span v-if="reply.is_admin" class="comment-badge comment-badge--admin">
                        <n-icon size="12"><shield-checkmark-outline /></n-icon>
                        管理
                      </span>
                      <span
                        v-if="reply.is_plugin_author"
                        class="comment-badge comment-badge--author"
                      >
                        <n-icon size="12"><checkmark-circle-outline /></n-icon>
                        作者
                      </span>
                      <span class="comment-floor">#{{ reply.floor || "-" }}</span>
                    </div>

                    <time
                      v-if="reply.created_at"
                      class="comment-time"
                      :datetime="reply.created_at"
                      :title="formatFullTime(reply.created_at)"
                    >
                      {{ formatRelativeTime(reply.created_at) }}
                    </time>
                  </div>

                  <div class="comment-body-wrap">
                    <comment-markdown-preview
                      :content="reply.body"
                      :editor-id="`plugin-comment-preview-${reply.id}`"
                    />
                  </div>

                  <div class="comment-actions">
                    <div class="comment-actions__left">
                      <button
                        v-if="likesEnabled"
                        type="button"
                        class="action-pill action-pill--like"
                        :class="{ 'is-liked': Boolean(reply.liked) }"
                        :aria-pressed="Boolean(reply.liked)"
                        @click="toggleLike(reply)"
                      >
                        <n-icon size="14">
                          <thumbs-up v-if="reply.liked" />
                          <thumbs-up-outline v-else />
                        </n-icon>
                        <span>{{ reply.liked ? "已赞" : "点赞" }}</span>
                        <span class="action-pill__count">{{ reply.likes || 0 }}</span>
                      </button>
                    </div>

                    <button
                      v-if="reply.can_delete"
                      type="button"
                      class="action-pill action-pill--danger"
                      @click="deleteComment(reply)"
                    >
                      <n-icon size="14"><trash-outline /></n-icon>
                      <span>删除</span>
                    </button>
                  </div>
                </div>
              </article>
            </div>
          </div>
        </div>
      </article>
    </div>
  </section>
</template>

<style scoped>
.plugin-comments {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  min-width: 0;
  gap: 18px;
  margin-top: 28px;
  padding-top: 24px;
  border-top: 1px solid var(--border-base, var(--n-border-color));
  color: var(--text-primary, var(--n-text-color));
}

.comments-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}

.comments-header__title {
  display: flex;
  align-items: center;
  gap: 8px;
}

.comments-header__icon {
  color: var(--primary-color);
}

.comments-header h3 {
  margin: 0;
  font-size: 18px;
  font-weight: 700;
  color: var(--text-primary, var(--n-text-color));
}

.comments-count-pill {
  padding: 2px 9px;
  border: 1px solid var(--border-base);
  border-radius: 999px;
  background: var(--bg-hover);
  color: var(--text-secondary);
  font-size: 12px;
  font-weight: 600;
  font-variant-numeric: tabular-nums;
}

.markdown-support-pill {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 3px 9px;
  border: 1px solid var(--border-base);
  border-radius: 999px;
  color: var(--text-tertiary);
  font-size: 12px;
}

.comment-composer {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  min-width: 0;
  gap: 12px;
  padding: 14px 16px;
  background: var(--bg-card);
  border: 1px solid var(--border-base);
  border-radius: 10px;
  box-shadow: var(--shadow-sm);
}

.comment-composer__author {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
}

.comment-composer__name {
  font-size: 13.5px;
  font-weight: 600;
  color: var(--text-primary);
}

.comment-composer__guest-tip {
  color: var(--text-tertiary);
  font-size: 12px;
}

.comment-editor-slot {
  min-width: 0;
  max-width: 100%;
  min-height: 210px;
}

.comment-editor-slot--compact {
  min-height: 165px;
}

.comment-composer__footer {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 10px;
  padding-top: 10px;
  border-top: 1px solid var(--border-base);
}

.composer-shortcut-hint {
  color: var(--text-tertiary);
  font-size: 12px;
}

.comment-empty {
  padding: 28px 16px;
  border: 1px dashed var(--border-base);
  border-radius: 10px;
  background: color-mix(in srgb, var(--bg-hover) 45%, var(--bg-card));
}

.comment-list {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  min-width: 0;
  gap: 14px;
}

.comment-card {
  min-width: 0;
  max-width: 100%;
  padding: 16px 18px;
  background: var(--bg-card);
  border: 1px solid var(--border-base);
  border-radius: 10px;
  box-shadow: var(--shadow-sm);
  transition: border-color 0.16s ease;
}

.comment-card:hover {
  border-color: color-mix(in srgb, var(--border-hover) 72%, var(--border-base));
}

.comment-row,
.reply-item {
  display: grid;
  grid-template-columns: auto minmax(0, 1fr);
  gap: 12px;
  align-items: start;
}

.comment-main,
.reply-main {
  min-width: 0;
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  gap: 8px;
}

.comment-meta {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
}

.comment-user {
  min-width: 0;
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
}

.comment-author-link,
.comment-author-name {
  font-size: 14px;
  font-weight: 700;
  color: var(--text-primary);
  text-decoration: none;
  overflow-wrap: anywhere;
}

.comment-author-link:hover {
  color: var(--primary-color);
}

.comment-floor {
  padding: 1px 6px;
  border-radius: 999px;
  background: var(--bg-hover);
  color: var(--text-tertiary);
  font-family: var(--font-family-mono);
  font-size: 11.5px;
  font-weight: 500;
}

.comment-badge {
  display: inline-flex;
  align-items: center;
  gap: 3px;
  padding: 1px 6px;
  border: 1px solid currentColor;
  border-radius: 999px;
  font-size: 11px;
  font-weight: 600;
  line-height: 1.35;
}

.comment-badge--admin {
  color: var(--primary-color);
  background: var(--primary-light);
}

.comment-badge--author {
  color: var(--success-color);
  background: color-mix(in srgb, var(--success-color) 12%, transparent);
}

.comment-time {
  flex-shrink: 0;
  color: var(--text-tertiary);
  font-size: 12px;
}

.comment-body-wrap {
  min-width: 0;
  color: var(--text-secondary, var(--n-text-color-2));
  overflow-wrap: anywhere;
}

.comment-actions {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 8px;
  margin-top: 2px;
}

.comment-actions__left {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
}

.action-pill {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 4px 10px;
  border: 1px solid var(--border-base);
  border-radius: 999px;
  background: transparent;
  color: var(--text-secondary);
  font-size: 12px;
  font-weight: 500;
  line-height: 1.25;
  cursor: pointer;
  transition:
    color 0.16s ease,
    border-color 0.16s ease,
    background-color 0.16s ease;
}

.action-pill:hover:not(:disabled),
.action-pill:focus-visible:not(:disabled) {
  color: var(--primary-color);
  border-color: var(--primary-color);
  background: var(--primary-light);
  outline: none;
}

.action-pill:disabled {
  opacity: 0.5;
  cursor: not-allowed;
}

.action-pill.is-liked,
.action-pill.is-active {
  color: var(--primary-color);
  border-color: var(--primary-color);
  background: var(--primary-light);
  font-weight: 600;
}

.action-pill--danger:hover:not(:disabled),
.action-pill--danger:focus-visible:not(:disabled) {
  color: var(--error-color);
  border-color: var(--error-color);
  background: color-mix(in srgb, var(--error-color) 10%, transparent);
}

.action-pill__count {
  font-family: var(--font-family-mono);
  font-size: 11.5px;
  font-variant-numeric: tabular-nums;
}

.reply-composer {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  min-width: 0;
  gap: 10px;
  margin-top: 6px;
  padding: 12px 14px;
  border: 1px solid var(--border-base);
  border-radius: 8px;
  background: color-mix(in srgb, var(--bg-hover) 68%, var(--bg-card));
}

.reply-composer__header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  color: var(--text-secondary);
  font-size: 12.5px;
  font-weight: 600;
}

.reply-close-btn {
  display: inline-grid;
  place-items: center;
  width: 24px;
  height: 24px;
  padding: 0;
  border: 0;
  border-radius: 6px;
  background: transparent;
  color: var(--text-tertiary);
  cursor: pointer;
}

.reply-close-btn:hover {
  background: var(--bg-hover);
  color: var(--text-primary);
}

.reply-composer__actions {
  display: flex;
  align-items: center;
  justify-content: flex-end;
  gap: 8px;
}

.reply-thread {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  min-width: 0;
  margin-top: 6px;
  padding: 4px 14px;
  border: 1px solid var(--border-base);
  border-left: 3px solid color-mix(in srgb, var(--primary-color) 42%, var(--border-base));
  border-radius: 8px;
  background: color-mix(in srgb, var(--bg-hover) 58%, var(--bg-card));
}

.reply-item {
  padding: 12px 0;
  border-bottom: 1px solid var(--border-base);
}

.reply-item:last-child {
  border-bottom: 0;
}

@media (max-width: 640px) {
  .comment-composer,
  .comment-card {
    padding: 12px;
  }

  .comment-row,
  .reply-item {
    gap: 10px;
  }

  .comment-meta {
    align-items: flex-start;
    flex-direction: column;
    gap: 4px;
  }

  .reply-thread {
    padding: 4px 10px;
  }
}
</style>
