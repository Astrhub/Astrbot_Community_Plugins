// @vitest-environment jsdom

import { nextTick } from "vue";
import { flushPromises, mount } from "@vue/test-utils";
import { createTestingPinia } from "@pinia/testing";
import { beforeEach, describe, expect, it, vi } from "vite-plus/test";
import AnnouncementButton from "./AnnouncementButton.vue";
import { usePluginStore } from "../stores/plugins";

vi.mock("naive-ui", async (importOriginal) => {
  const original = await importOriginal<typeof import("naive-ui")>();
  const { defineComponent, h } = await import("vue");
  return {
    ...original,
    NModal: defineComponent({
      props: { show: Boolean },
      setup:
        (props, { slots }) =>
        () =>
          props.show
            ? h("section", { role: "dialog" }, [slots.default?.(), slots.footer?.()])
            : null,
    }),
  };
});

const announcement = {
  id: 1,
  title: "站点更新",
  body: "欢迎使用插件市场",
  author_user_id: "core-1",
  created_at: "2026-11-26T10:00:00Z",
  updated_at: "2026-11-26T10:00:00Z",
};

function setup() {
  const pinia = createTestingPinia({ createSpy: vi.fn });
  const store = usePluginStore(pinia);
  vi.mocked(store.loadAnnouncements).mockResolvedValue([]);
  const wrapper = mount(AnnouncementButton, {
    global: {
      plugins: [pinia],
    },
  });
  return { wrapper, store };
}

describe("AnnouncementButton", () => {
  beforeEach(() => {
    localStorage.clear();
  });

  it("opens when announcements arrive and remembers them across visits while allowing manual reopening", async () => {
    const first = setup();
    expect(first.wrapper.find("button").exists()).toBe(false);
    first.store.announcements = [announcement];
    await nextTick();
    expect(localStorage.getItem("astrhub_announcements_seen_v1")).toBeNull();
    await flushPromises();
    await vi.dynamicImportSettled();
    await flushPromises();
    expect(first.wrapper.get('[role="dialog"]').text()).toContain(announcement.body);
    expect(localStorage.getItem("astrhub_announcements_seen_v1")).not.toBeNull();
    await first.wrapper.get('[role="dialog"] button').trigger("click");
    expect(first.wrapper.find('[role="dialog"]').exists()).toBe(false);
    first.wrapper.unmount();

    const second = setup();
    second.store.announcements = [announcement];
    await flushPromises();
    expect(second.wrapper.find('[role="dialog"]').exists()).toBe(false);
    await second.wrapper.get('button[aria-label="查看站点公告"]').trigger("click");
    await vi.dynamicImportSettled();
    await flushPromises();
    expect(second.wrapper.get('[role="dialog"]').text()).toContain(announcement.body);
    second.wrapper.unmount();
  });

  it("opens again for edited content or a newly published announcement", async () => {
    const { wrapper, store } = setup();
    store.announcements = [announcement];
    await flushPromises();
    await vi.dynamicImportSettled();
    await flushPromises();
    await wrapper.get('[role="dialog"] button').trigger("click");
    store.announcements = [{ ...announcement, body: "更新后的公告" }];
    await flushPromises();
    expect(wrapper.get('[role="dialog"]').text()).toContain("更新后的公告");
    await wrapper.get('[role="dialog"] button').trigger("click");
    store.announcements = [{ ...announcement, id: 2, title: "新公告" }, announcement];
    await flushPromises();
    expect(wrapper.get('[role="dialog"]').text()).toContain("新公告");
    wrapper.unmount();
  });
});
