// @vitest-environment jsdom

import { defineComponent, nextTick, ref } from "vue";
import { mount } from "@vue/test-utils";
import { createPinia } from "pinia";
import { createMemoryHistory, createRouter } from "vue-router";
import { NConfigProvider, NDialogProvider, NMessageProvider } from "naive-ui";
import { describe, expect, it } from "vite-plus/test";
import PluginCard from "./PluginCard.vue";
import type { Plugin } from "@/types";
import { usePluginStore } from "@/stores/plugins";

const plugin: Plugin = {
  id: "astrbot_plugin_new",
  name: "astrbot_plugin_new",
  display_name: "New Plugin",
  version: "",
  logo: "",
  desc: "Plugin card fixture",
  author: "Alice",
  owner_username: "Alice",
  repo: "https://github.com/alice/astrbot_plugin_new",
  tags: ["demo"],
  category: "utility",
  stars: 12,
  likes: 7,
  comments_count: 3,
  download_count: 42,
  list_index: 0,
  created_at: new Date().toISOString(),
};

describe("PluginCard", () => {
  it("renders colored metrics and the NEW title badge", async () => {
    const router = createRouter({
      history: createMemoryHistory(),
      routes: [
        { path: "/", component: { template: "<div />" } },
        { path: "/author/:username", name: "AuthorPage", component: { template: "<div />" } },
        {
          path: "/plugin/:username/:name",
          name: "PluginDetails",
          component: { template: "<div />" },
        },
      ],
    });
    await router.push("/");
    await router.isReady();

    const cardPlugin = ref({ ...plugin, short_desc: "卡片短描述" });
    const Host = defineComponent({
      components: {
        NConfigProvider,
        NDialogProvider,
        NMessageProvider,
        PluginCard,
      },
      setup: () => ({ plugin: cardPlugin }),
      template: `
        <n-config-provider>
          <n-message-provider>
            <n-dialog-provider>
              <plugin-card :plugin="plugin" />
            </n-dialog-provider>
          </n-message-provider>
        </n-config-provider>
      `,
    });
    const pinia = createPinia();
    usePluginStore(pinia).apiBaseUrl = "https://api.example/";
    const wrapper = mount(Host, { global: { plugins: [pinia, router] } });
    expect(wrapper.find(".version-author span").text()).toBe("未知");

    expect(wrapper.find(".metric-item--star").text()).toContain("12");
    expect(wrapper.find(".metric-item--like").text()).toContain("7");
    expect(wrapper.find(".metric-item--comment").text()).toContain("3");
    expect(wrapper.find(".metric-item--download").text()).toContain("42");
    expect(wrapper.find(".new-badge").text()).toBe("NEW");
    expect(wrapper.get(".author-profile-action").attributes("href")).toBe("/author/Alice");
    expect(wrapper.get(".description").text()).toBe("卡片短描述");
    cardPlugin.value.short_desc = "";
    await nextTick();
    expect(wrapper.get(".description").text()).toBe(plugin.desc);
    cardPlugin.value.desc = "";
    await nextTick();
    expect(wrapper.get(".description").text()).toBe("");
    cardPlugin.value = {
      ...plugin,
      short_desc: "",
      hosting_mode: "zip",
      repo: "",
      logo: "/v1/plugins/astrbot_plugin_new/logo",
    };
    await nextTick();
    expect(wrapper.get(".zip-hosted-badge").text()).toBe("ZIP 托管");
    expect(wrapper.get(".plugin-logo").attributes("src")).toBe(
      "https://api.example/v1/plugins/astrbot_plugin_new/logo",
    );
    expect(wrapper.find('[aria-label="复制仓库链接"]').exists()).toBe(false);
    wrapper.unmount();
  });

  it("hides the author profile action when showSocialLink is false", async () => {
    const router = createRouter({
      history: createMemoryHistory(),
      routes: [
        { path: "/", component: { template: "<div />" } },
        { path: "/author/:username", name: "AuthorPage", component: { template: "<div />" } },
        {
          path: "/plugin/:username/:name",
          name: "PluginDetails",
          component: { template: "<div />" },
        },
      ],
    });
    await router.push("/");
    await router.isReady();

    const Host = defineComponent({
      components: {
        NConfigProvider,
        NDialogProvider,
        NMessageProvider,
        PluginCard,
      },
      setup: () => ({ plugin }),
      template: `
        <n-config-provider>
          <n-message-provider>
            <n-dialog-provider>
              <plugin-card :plugin="plugin" :show-social-link="false" />
            </n-dialog-provider>
          </n-message-provider>
        </n-config-provider>
      `,
    });
    const wrapper = mount(Host, { global: { plugins: [createPinia(), router] } });
    expect(wrapper.find(".author-profile-action").exists()).toBe(false);
    wrapper.unmount();
  });

  it("omits the detail link when plugin has no canonical owner path", async () => {
    const router = createRouter({
      history: createMemoryHistory(),
      routes: [
        { path: "/", component: { template: "<div />" } },
        {
          path: "/plugin/:username/:name",
          name: "PluginDetails",
          component: { template: "<div />" },
        },
      ],
    });
    await router.push("/");
    await router.isReady();

    const ownerlessPlugin: Plugin = {
      ...plugin,
      owner_username: "",
      owner_github_login: "",
      canonical_path: "",
    };
    const Host = defineComponent({
      components: {
        NConfigProvider,
        NDialogProvider,
        NMessageProvider,
        PluginCard,
      },
      setup: () => ({ plugin: ownerlessPlugin }),
      template: `
        <n-config-provider>
          <n-message-provider>
            <n-dialog-provider>
              <plugin-card :plugin="plugin" />
            </n-dialog-provider>
          </n-message-provider>
        </n-config-provider>
      `,
    });
    const wrapper = mount(Host, { global: { plugins: [createPinia(), router] } });

    expect(wrapper.find(".plugin-card__detail-link").exists()).toBe(false);
    expect(wrapper.get(".plugin-name").text()).toBe("New Plugin");
    expect(wrapper.get(".description").text()).toBe("Plugin card fixture");
    wrapper.unmount();
  });

  it("shows the market publisher handle instead of yaml author", async () => {
    const router = createRouter({
      history: createMemoryHistory(),
      routes: [
        { path: "/", component: { template: "<div />" } },
        { path: "/author/:username", name: "AuthorPage", component: { template: "<div />" } },
        {
          path: "/plugin/:username/:name",
          name: "PluginDetails",
          component: { template: "<div />" },
        },
      ],
    });
    await router.push("/");
    await router.isReady();

    const listed: Plugin = {
      ...plugin,
      author: "Alice Name",
      owner_username: "AlicePublic",
      owner_github_login: "AliceGH",
    };
    const Host = defineComponent({
      components: {
        NConfigProvider,
        NDialogProvider,
        NMessageProvider,
        PluginCard,
      },
      setup: () => ({ plugin: listed }),
      template: `
        <n-config-provider>
          <n-message-provider>
            <n-dialog-provider>
              <plugin-card :plugin="plugin" />
            </n-dialog-provider>
          </n-message-provider>
        </n-config-provider>
      `,
    });
    const wrapper = mount(Host, { global: { plugins: [createPinia(), router] } });
    expect(wrapper.get(".author-button").text()).toBe("@AlicePublic");
    expect(wrapper.get(".author-button").attributes("href")).toBe("/author/AlicePublic");
    expect(wrapper.get(".author-profile-action").attributes("href")).toBe("/author/AlicePublic");
    expect(wrapper.get(".author-profile-action").attributes("aria-label")).toBe("发布者主页");
    wrapper.unmount();
  });

  it("keeps the social_link fallback labeled as the source author homepage", async () => {
    const router = createRouter({
      history: createMemoryHistory(),
      routes: [
        { path: "/", component: { template: "<div />" } },
        {
          path: "/plugin/:username/:name",
          name: "PluginDetails",
          component: { template: "<div />" },
        },
      ],
    });
    await router.push("/");
    await router.isReady();

    const ownerless: Plugin = {
      ...plugin,
      author: "Alice Name",
      owner_username: "",
      owner_github_login: "",
      social_link: "https://alice.example.com",
      canonical_path: "",
    };
    const Host = defineComponent({
      components: {
        NConfigProvider,
        NDialogProvider,
        NMessageProvider,
        PluginCard,
      },
      setup: () => ({ plugin: ownerless }),
      template: `
        <n-config-provider>
          <n-message-provider>
            <n-dialog-provider>
              <plugin-card :plugin="plugin" />
            </n-dialog-provider>
          </n-message-provider>
        </n-config-provider>
      `,
    });
    const wrapper = mount(Host, { global: { plugins: [createPinia(), router] } });
    expect(wrapper.get(".author-button").text()).toBe("@community");
    expect(wrapper.find('[aria-label="作者主页"]').exists()).toBe(true);
    expect(wrapper.find(".author-profile-action").exists()).toBe(false);
    wrapper.unmount();
  });
});
