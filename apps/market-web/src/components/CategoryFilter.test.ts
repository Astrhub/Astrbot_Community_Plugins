// @vitest-environment jsdom
import { mount } from "@vue/test-utils";
import { createMemoryHistory, createRouter } from "vue-router";
import { describe, expect, it } from "vite-plus/test";
import CategoryFilter from "./CategoryFilter.vue";

describe("CategoryFilter", () => {
  it("renders crawlable router-links with counts and marks the active category", async () => {
    const router = createRouter({
      history: createMemoryHistory(),
      routes: [{ path: "/", component: { template: "<div />" } }],
    });
    await router.push("/?category=utility");
    await router.isReady();

    const wrapper = mount(CategoryFilter, {
      props: {
        modelValue: "utility",
        options: [
          { label: "全部", value: "all", count: 12, to: { path: "/", query: {} } },
          {
            label: "实用工具",
            value: "utility",
            count: 5,
            to: { path: "/", query: { category: "utility" } },
          },
          {
            label: "AI 对话",
            value: "ai_context",
            count: 7,
            to: { path: "/", query: { category: "ai_context" } },
          },
        ],
      },
      global: {
        plugins: [router],
      },
    });

    const links = wrapper.findAll("a.category-chip");
    expect(links).toHaveLength(3);
    expect(links[0]!.attributes("href")).toBe("/");
    expect(links[1]!.attributes("href")).toBe("/?category=utility");
    expect(links[1]!.classes()).toContain("is-active");
    expect(links[1]!.attributes("aria-current")).toBe("true");
    expect(links[2]!.attributes("href")).toBe("/?category=ai_context");
    expect(links[2]!.attributes("aria-current")).toBeUndefined();
    expect(links[1]!.text()).toContain("实用工具");
    expect(links[1]!.text()).toContain("5");

    wrapper.unmount();
  });

  it("emits update:modelValue when rendered as button options without routes", async () => {
    const wrapper = mount(CategoryFilter, {
      props: {
        modelValue: "all",
        options: [
          { label: "全部", value: "all", count: 10 },
          { label: "游戏", value: "game", count: 4 },
        ],
      },
    });

    const buttons = wrapper.findAll("button.category-chip");
    expect(buttons).toHaveLength(2);
    expect(buttons[0]!.attributes("aria-pressed")).toBe("true");

    await buttons[1]!.trigger("click");
    expect(wrapper.emitted("update:modelValue")).toEqual([["game"]]);
    wrapper.unmount();
  });

  it("hides the filter bar when only the 'all' option is present", () => {
    const wrapper = mount(CategoryFilter, {
      props: {
        modelValue: "all",
        options: [{ label: "全部", value: "all", count: 0 }],
      },
    });

    expect(wrapper.find(".category-filter").exists()).toBe(false);
    wrapper.unmount();
  });
});
