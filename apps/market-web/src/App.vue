<script setup lang="ts">
import { computed, onMounted, ref } from "vue";
import { useHead } from "@unhead/vue";
import { useRoute, useRouter } from "vue-router";
import { storeToRefs } from "pinia";
import {
  darkTheme,
  NAlert,
  NButton,
  NConfigProvider,
  NDialogProvider,
  NMessageProvider,
} from "naive-ui";
import BackToTop from "./components/BackToTop.vue";
import IrisMask from "./components/IrisMask.vue";
import { darkThemeOverrides, lightThemeOverrides } from "./config/darkTheme";
import { usePluginStore } from "./stores/plugins";
import { useAuthStore } from "./stores/auth";
import { useSiteStore } from "./stores/site";

import type { SiteConfig } from "./types";

const store = usePluginStore();
const siteStore = useSiteStore();
const authStore = useAuthStore();
store.initTheme();
const { irisMaskActive, irisMaskPosition, isDarkMode } = storeToRefs(store);
const route = useRoute();
const router = useRouter();
const backToTopHiddenRoutes = new Set([
  "/submit",
  "/settings",
  "/admin",
  "/admin/settings",
  "/admin/plugins",
  "/plugin-workbench",
]);
const showBackToTop = computed(() => !backToTopHiddenRoutes.has(route.path));

useHead(() => ({
  meta: route.meta.noindex ? [{ name: "robots", content: "noindex,nofollow" }] : [],
}));

const bootError = ref("");
const bootRetrying = ref(false);

async function initializeApp(): Promise<void> {
  if (bootRetrying.value) return;
  bootRetrying.value = true;
  try {
    let loadedSite: SiteConfig | null = null;
    try {
      loadedSite = await siteStore.loadSiteConfig();
    } finally {
      document.documentElement.classList.remove("site-config-loading");
    }
    let setupRequired = false;
    if (typeof loadedSite?.setup_required === "boolean") {
      setupRequired = loadedSite.setup_required;
    } else {
      try {
        setupRequired = (await siteStore.loadSetupStatus()).required;
      } catch {
        bootError.value = "加载安装状态失败，请稍后重试";
        return;
      }
    }
    if (setupRequired) {
      if (route.path !== "/setup") await router.replace("/setup");
      bootError.value = "";
      return;
    }
    await authStore.loadCurrentUser();
    bootError.value = "";
  } catch {
    bootError.value = "加载站点状态失败，请稍后重试";
  } finally {
    document.documentElement.classList.remove("auth-session-loading");
    bootRetrying.value = false;
  }
}

onMounted(() => {
  void initializeApp();
});
</script>

<template>
  <n-config-provider
    :theme="isDarkMode ? darkTheme : null"
    :theme-overrides="isDarkMode ? darkThemeOverrides : lightThemeOverrides"
  >
    <n-message-provider>
      <n-dialog-provider>
        <div class="app-container" :class="{ dark: isDarkMode }">
          <back-to-top v-if="showBackToTop" />
          <n-alert
            v-if="bootError"
            type="error"
            :bordered="false"
            class="app-boot-error"
            role="alert"
          >
            <div class="app-boot-error__content">
              <span>{{ bootError }}</span>
              <n-button size="small" :loading="bootRetrying" @click="initializeApp">重试</n-button>
            </div>
          </n-alert>
          <router-view />
        </div>
      </n-dialog-provider>
    </n-message-provider>
  </n-config-provider>
  <iris-mask :is-active="irisMaskActive" :position="irisMaskPosition" />
</template>

<style>
body {
  margin: 0;
  color: var(--text-primary);
  background: var(--bg-base);
  font-family:
    -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif;
}

.app-container,
.main-layout {
  min-height: 100vh;
  display: flex;
  flex-direction: column;
  color: var(--text-primary);
  background: var(--bg-base);
}

.app-boot-error {
  max-width: 920px;
  margin: 16px auto 0;
}

.app-boot-error__content {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
}
</style>
