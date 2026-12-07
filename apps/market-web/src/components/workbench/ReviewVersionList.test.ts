// @vitest-environment jsdom

import { mount } from "@vue/test-utils";
import { createMemoryHistory, createRouter } from "vue-router";
import { describe, expect, it } from "vite-plus/test";
import type { PluginArtifact } from "@/types/artifacts";
import ReviewVersionList from "./ReviewVersionList.vue";

function version(id: string): PluginArtifact {
  return {
    id,
    plugin_id: "astrbot_plugin_calendar",
    version: "1.0",
    normalized_version: "1.0",
    source_type: "upload",
    archive_sha256: "a".repeat(64),
    size_bytes: 1,
    review_status: "pending_review",
    publication_status: "unpublished",
    risk_level: "none",
    created_at: "2026-07-10T00:00:00Z",
    updated_at: "2026-07-10T00:00:00Z",
  };
}

describe("grouped version links", () => {
  it("preserves the active deep link and intercepts only plain primary clicks", async () => {
    const router = createRouter({
      history: createMemoryHistory(),
      routes: [{ path: "/plugin-workbench", name: "PluginWorkbench", component: {} }],
    });
    const path = "/plugin-workbench?artifact=a&view=diff&diff=old&status=all&page=2";
    await router.push(path);
    const wrapper = mount(ReviewVersionList, {
      props: { artifacts: [version("a"), version("b")], selectedId: "a", grouped: true },
      global: { plugins: [router] },
    });
    const [active, other] = wrapper.findAll("a");
    expect(active!.attributes("href")).toBe(path);
    const url = new URL(other!.attributes("href")!, "https://market.example");
    expect(Object.fromEntries(url.searchParams)).toEqual({
      artifact: "b",
      view: "summary",
      side: "current",
      status: "all",
      page: "2",
    });
    for (const init of [
      { ctrlKey: true },
      { metaKey: true },
      { shiftKey: true },
      { altKey: true },
      { button: 1 },
      {},
    ]) {
      const event = new MouseEvent("click", { bubbles: true, cancelable: true, ...init });
      let intercepted = false;
      other!.element.addEventListener(
        "click",
        (e: Event) => {
          intercepted = e.defaultPrevented;
          e.preventDefault();
        },
        { once: true },
      );
      other!.element.dispatchEvent(event);
      expect(intercepted).toBe(Object.keys(init).length === 0);
    }
    expect(wrapper.emitted("select")).toEqual([["b"]]);
    await wrapper.setProps({ grouped: false });
    expect(wrapper.findAll("button")).toHaveLength(2);
    expect(wrapper.find("a").exists()).toBe(false);
  });
});
