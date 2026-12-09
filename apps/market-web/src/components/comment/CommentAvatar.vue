<script setup lang="ts">
import { computed, shallowRef, watch } from "vue";
import { NIcon } from "naive-ui";
import { PersonOutline } from "@vicons/ionicons5";
import { usePluginStore } from "@/stores/plugins";
import { avatarVariantUrl, resolveAuthorAvatarUrl, resolveMyAvatarUrl } from "@/utils/github";

const {
  avatarUrl = "",
  username = "",
  displayName,
  size = 36,
  isCurrentUser = false,
  linkable = true,
} = defineProps<{
  avatarUrl?: string;
  username?: string;
  displayName: string;
  size?: number;
  isCurrentUser?: boolean;
  linkable?: boolean;
}>();

const store = usePluginStore();
const loadFailed = shallowRef(false);

const resolvedSrc = computed(() => {
  const raw = String(avatarUrl || "").trim();
  if (!raw) return "";
  const resolved = isCurrentUser
    ? resolveMyAvatarUrl(raw, store.apiBaseUrl)
    : resolveAuthorAvatarUrl(raw, username, store.apiBaseUrl);
  return avatarVariantUrl(resolved, 64);
});

watch(resolvedSrc, () => {
  loadFailed.value = false;
});

const showImage = computed(() => Boolean(resolvedSrc.value) && !loadFailed.value);
const authorPath = computed(() => {
  const handle = String(username || "").trim();
  return linkable && handle ? `/author/${encodeURIComponent(handle)}` : "";
});
const initialChar = computed(() => {
  const text = String(displayName || username || "").trim();
  return text ? text.charAt(0).toUpperCase() : "";
});
const avatarStyle = computed(() => ({
  width: `${size}px`,
  height: `${size}px`,
  fontSize: `${Math.max(12, Math.round(size * 0.42))}px`,
}));
</script>

<template>
  <router-link
    v-if="authorPath"
    :to="authorPath"
    class="comment-avatar-link"
    :aria-label="`查看 ${displayName} 的主页`"
  >
    <span class="comment-avatar" :style="avatarStyle">
      <img
        v-if="showImage"
        :src="resolvedSrc"
        :alt="`${displayName} 的头像`"
        :width="size"
        :height="size"
        loading="lazy"
        referrerpolicy="no-referrer"
        class="comment-avatar__img"
        @error="loadFailed = true"
      />
      <span v-else-if="initialChar" class="comment-avatar__initial" aria-hidden="true">
        {{ initialChar }}
      </span>
      <n-icon v-else class="comment-avatar__icon" aria-hidden="true">
        <person-outline />
      </n-icon>
    </span>
  </router-link>

  <span v-else class="comment-avatar" :style="avatarStyle">
    <img
      v-if="showImage"
      :src="resolvedSrc"
      :alt="`${displayName} 的头像`"
      :width="size"
      :height="size"
      loading="lazy"
      referrerpolicy="no-referrer"
      class="comment-avatar__img"
      @error="loadFailed = true"
    />
    <span v-else-if="initialChar" class="comment-avatar__initial" aria-hidden="true">
      {{ initialChar }}
    </span>
    <n-icon v-else class="comment-avatar__icon" aria-hidden="true">
      <person-outline />
    </n-icon>
  </span>
</template>

<style scoped>
.comment-avatar-link {
  display: inline-flex;
  flex-shrink: 0;
  border-radius: 50%;
  text-decoration: none;
}

.comment-avatar-link:focus-visible {
  outline: 2px solid var(--primary-color);
  outline-offset: 2px;
}

.comment-avatar {
  display: inline-grid;
  place-items: center;
  flex-shrink: 0;
  overflow: hidden;
  border-radius: 50%;
  border: 1px solid var(--border-base);
  background: var(--logo-bg);
  color: var(--primary-color);
  font-weight: 700;
  user-select: none;
  transition: border-color 0.16s ease;
}

.comment-avatar-link:hover .comment-avatar {
  border-color: var(--primary-color);
}

.comment-avatar__img {
  width: 100%;
  height: 100%;
  display: block;
  object-fit: cover;
}

.comment-avatar__initial {
  line-height: 1;
}

.comment-avatar__icon {
  font-size: 1em;
}
</style>
