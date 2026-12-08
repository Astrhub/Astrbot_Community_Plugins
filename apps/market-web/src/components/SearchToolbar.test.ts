// @vitest-environment jsdom

import { mount } from "@vue/test-utils";
import { NConfigProvider } from "naive-ui";
import { describe, expect, it } from "vite-plus/test";
import SearchToolbar from "./SearchToolbar.vue";

function mountToolbar(props: Record<string, unknown> = {}) {
  return mount(SearchToolbar, {
    props: {
      ...props,
    },
    global: {
      components: { NConfigProvider },
    },
  });
}

describe("SearchToolbar", () => {
  it("omits category dropdown and fuzzy mode toggle while handling search input and clear", async () => {
    const wrapper = mountToolbar({ searchQuery: "天气", currentPage: 3 });

    expect(wrapper.find(".search-mode").exists()).toBe(false);
    expect(wrapper.find(".category-select").exists()).toBe(false);
    expect(wrapper.find('button[aria-label="使用模糊搜索"]').exists()).toBe(false);

    const input = wrapper.get('input[name="plugin-search"]');
    expect(input.attributes("maxlength")).toBe("128");
    await input.setValue("翻译");
    expect(wrapper.emitted("update:searchQuery")).toEqual([["翻译"]]);
    expect(wrapper.emitted("update:currentPage")).toEqual([[1]]);

    await input.trigger("compositionstart");
    (input.element as HTMLInputElement).value = "tian";
    await input.trigger("input");
    expect(wrapper.emitted("update:searchQuery")).toEqual([["翻译"]]);

    (input.element as HTMLInputElement).value = "天气";
    await input.trigger("compositionend");
    expect(wrapper.emitted("update:searchQuery")).toEqual([["翻译"], ["天气"]]);

    await wrapper.get('button[aria-label="清除搜索"]').trigger("click");
    expect(wrapper.emitted("update:searchQuery")?.at(-1)).toEqual([""]);

    wrapper.unmount();
  });

  it("reuses the direction button as the random refresh action", async () => {
    const wrapper = mountToolbar({ sortBy: "random", sortDirection: "asc" });

    await wrapper.get('button[aria-label="换一批随机推荐"]').trigger("click");
    expect(wrapper.emitted("refreshRandom")).toHaveLength(1);
    expect(wrapper.emitted("update:sortDirection")).toBeUndefined();

    await wrapper.setProps({ sortBy: "stars" });
    await wrapper.get('button[aria-label="切换为倒序"]').trigger("click");
    expect(wrapper.emitted("update:sortDirection")).toEqual([["desc"]]);

    wrapper.unmount();
  });
});
