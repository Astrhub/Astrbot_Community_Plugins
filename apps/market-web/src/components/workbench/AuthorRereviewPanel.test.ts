// @vitest-environment jsdom
import { flushPromises, mount } from "@vue/test-utils";
import { createPinia } from "pinia";
import { afterEach, describe, expect, it, vi } from "vite-plus/test";
import type { PluginArtifact } from "@/types/artifacts";
import AuthorRereviewPanel from "./AuthorRereviewPanel.vue";

const artifact: PluginArtifact = {
  id: "old",
  plugin_id: "plugin-1",
  owner_user_id: "publisher",
  submitted_by: "moderator",
  version: "v1",
  normalized_version: "1",
  source_type: "git",
  archive_sha256: "a".repeat(64),
  size_bytes: 1000,
  review_status: "processing_failed",
  publication_status: "unpublished",
  risk_level: "none",
  created_at: "2026-12-09T00:00:00Z",
  updated_at: "2026-12-09T00:00:00Z",
};

function panel(userId: string, row = artifact) {
  return mount(AuthorRereviewPanel, {
    props: { artifact: row, userId, busy: false },
    global: { plugins: [createPinia()] },
  });
}

afterEach(() => vi.unstubAllGlobals());

describe("owner source review", () => {
  it("requires ownership, regardless of who submitted the archive", async () => {
    const wrapper = panel("moderator");
    expect(wrapper.find("button").exists()).toBe(false);
    await wrapper.setProps({ userId: "publisher" });
    expect(wrapper.get("button").text()).toContain("重新拉源码审查");
    expect(wrapper.text()).toContain("所有插件合计每 3600 秒最多 5 次");
    await wrapper.setProps({ artifact: { ...artifact, review_status: "approved" } });
    expect(wrapper.find("button").exists()).toBe(false);
    wrapper.unmount();
  });

  it("submits only a request key, prevents double clicks and reports the reviewed commit", async () => {
    const pending = Promise.withResolvers<Response>();
    const fetcher = vi.fn(() => pending.promise);
    vi.stubGlobal("fetch", fetcher);
    const wrapper = panel("publisher");
    await wrapper.get("button").trigger("click");
    await wrapper.get("button").trigger("click");
    expect(fetcher).toHaveBeenCalledTimes(1);
    expect(fetcher).toHaveBeenCalledWith(expect.stringMatching(/\/old\/author-rereview$/), {
      credentials: "include",
      cache: "no-store",
      method: "POST",
      headers: { "content-type": "application/json" },
      body: expect.stringMatching(/^\{"idempotency_key":"[a-f\d-]{36}"\}$/),
    });
    const result = {
      outcome: "merged",
      previous_artifact_id: "old",
      artifact_id: "old",
      normalized_version: "1",
      previous_normalized_version: "1",
      source_commit_sha: "b".repeat(40),
    };
    pending.resolve(Response.json(result, { status: 202 }));
    await flushPromises();
    expect(wrapper.emitted("completed")).toEqual([[result]]);
    expect(wrapper.text()).toContain("没有重复排队");
    expect(wrapper.text()).toContain(result.source_commit_sha.slice(0, 12));
    wrapper.unmount();
  });

  it("displays the server's retry delay", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(Response.json({ error: "请在 317 秒后重试" }, { status: 429 })),
    );
    const wrapper = panel("publisher");
    await wrapper.get("button").trigger("click");
    await flushPromises();
    expect(wrapper.text()).toContain("317 秒后重试");
    expect(wrapper.emitted("completed")).toBeUndefined();
    wrapper.unmount();
  });
});
