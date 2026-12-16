// @vitest-environment jsdom

import { defineComponent } from "vue";
import { flushPromises, mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";
import { createMemoryHistory, createRouter } from "vue-router";
import { NConfigProvider, NDialogProvider, NMessageProvider } from "naive-ui";
import { describe, expect, it } from "vite-plus/test";
import Notifications from "./Notifications.vue";
import { usePluginStore } from "@/stores/plugins";
import { useAuthStore } from "@/stores/auth";
import { useSiteStore } from "@/stores/site";

describe("Notifications", () => {
  it("renders a module button and hides the site URL", async () => {
    const pinia = createPinia();
    setActivePinia(pinia);
    const store = usePluginStore();
    const authStore = useAuthStore();
    const siteStore = useSiteStore();
    authStore.currentUser = {
      id: "u1",
      public_username: "alice",
      github_login: "alice",
      role: "user",
    };
    siteStore.siteConfig = {
      ...siteStore.siteConfig,
      web_url: "https://plugins.eloina.cn",
    };
    authStore.loadCurrentUser = async () => undefined;
    store.loadNotifications = async () => ({
      items: [
        {
          id: "n1",
          user_id: "u1",
          type: "plugin_review",
          title: "插件版本需要修改",
          body: "请进入站内工作台查看审查意见。\n查看详情：https://plugins.eloina.cn/plugin-workbench?artifact=artifact-1",
          metadata: {
            action_path: "/plugin-workbench?artifact=artifact-1",
            action_label: "插件审查工作台",
          },
          read: true,
          created_at: "2026-12-05T04:00:00Z",
        },
      ],
      total: 1,
      page: 1,
      page_size: 20,
      limit: 20,
      offset: 0,
    });
    store.markNotificationsRead = async () => 0;

    const router = createRouter({
      history: createMemoryHistory(),
      routes: [
        { path: "/", component: { template: "<div />" } },
        { path: "/notifications", component: Notifications },
        { path: "/plugin-workbench", component: { template: "<div />" } },
      ],
    });
    await router.push("/notifications");
    await router.isReady();

    const Host = defineComponent({
      components: {
        NConfigProvider,
        NDialogProvider,
        NMessageProvider,
        Notifications,
      },
      template: `
        <n-config-provider>
          <n-message-provider>
            <n-dialog-provider>
              <notifications />
            </n-dialog-provider>
          </n-message-provider>
        </n-config-provider>
      `,
    });
    const wrapper = mount(Host, { global: { plugins: [pinia, router] } });
    await flushPromises();

    const button = wrapper.get(".site-action-button");
    expect(button.text()).toBe("插件审查工作台");
    expect(button.attributes("href")).toBe("/plugin-workbench?artifact=artifact-1");
    expect(wrapper.text()).toContain("请进入站内工作台查看审查意见。");
    expect(wrapper.text()).not.toContain("https://plugins.eloina.cn");
    wrapper.unmount();
  });
});
