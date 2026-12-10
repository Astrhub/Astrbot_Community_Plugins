<script setup lang="ts">
import { computed } from "vue";
import { useRoute } from "vue-router";
import { NResult } from "naive-ui";
import { usePluginStore } from "@/stores/plugins";
import PluginReportQueue from "@/components/workbench/PluginReportQueue.vue";
import PluginWorkbench from "./PluginWorkbench.vue";

const route = useRoute();
const store = usePluginStore();
const isAdmin = computed(
  () => store.currentUser?.role === "admin" || store.currentUser?.role === "core_admin",
);
</script>

<template>
  <PluginWorkbench v-if="route.query.view !== 'reports'" />
  <PluginReportQueue v-else-if="isAdmin" :key="store.currentUser?.id" />
  <main v-else class="workbench-forbidden">
    <div class="workbench-forbidden__card">
      <NResult status="403" description="只有管理员可以访问此视图。">
        <h1 class="workbench-forbidden__title">需要管理员权限</h1>
        <template #footer>
          <RouterLink replace class="workbench-forbidden__back" to="/plugin-workbench">
            返回工作台
          </RouterLink>
        </template>
      </NResult>
    </div>
  </main>
</template>

<style scoped>
.workbench-forbidden {
  min-height: 100vh;
  display: grid;
  place-items: center;
  padding: 32px 16px;
  background: var(--bg-base);
  color: var(--text-primary);
}

.workbench-forbidden__card {
  width: min(460px, 100%);
  padding: 28px 24px;
  background: var(--bg-card);
  border: 1px solid var(--border-base);
  border-radius: 12px;
}

.workbench-forbidden__title {
  margin: 0;
  font-size: 20px;
  font-weight: 600;
  color: var(--text-primary);
}

.workbench-forbidden__back {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  padding: 7px 16px;
  font-size: 13.5px;
  font-weight: 500;
  color: var(--text-primary);
  background: var(--bg-base);
  border: 1px solid var(--border-base);
  border-radius: 7px;
  text-decoration: none;
  transition:
    color 0.16s ease,
    border-color 0.16s ease,
    background-color 0.16s ease;
}

.workbench-forbidden__back:hover {
  color: var(--primary-color);
  border-color: var(--primary-color);
  background: var(--primary-light);
}
</style>
