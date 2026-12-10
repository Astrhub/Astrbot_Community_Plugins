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
  <main v-else>
    <NResult status="403" description="只有管理员可以访问此视图。">
      <h1>需要管理员权限</h1>
      <template #footer>
        <RouterLink replace to="/plugin-workbench">返回工作台</RouterLink>
      </template>
    </NResult>
  </main>
</template>
