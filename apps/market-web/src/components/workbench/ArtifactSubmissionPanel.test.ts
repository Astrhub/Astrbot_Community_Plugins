// @vitest-environment jsdom

import { mount, flushPromises } from "@vue/test-utils";
import { NSelect, NTabs } from "naive-ui";
import ZipPackageUploadCard from "../zip/ZipPackageUploadCard.vue";
import { chooseZip, clickUpload, diagnostics, zipFile } from "../zip/zipUploadFixtures";
import { describe, expect, it } from "vite-plus/test";
import ArtifactSubmissionPanel from "./ArtifactSubmissionPanel.vue";
import type { Plugin } from "@/types";
import type { PluginArtifact } from "@/types/artifacts";

const plugin: Plugin = {
  id: "astrbot_plugin_demo",
  name: "astrbot_plugin_demo",
  display_name: "Demo",
  version: "v1.0.0",
  logo: "",
  tags: [],
  category: "utility",
  stars: 0,
  likes: 0,
  comments_count: 0,
  list_index: 0,
};

const supersedes: PluginArtifact = {
  id: "artifact-old",
  plugin_id: "astrbot_plugin_demo",
  version: "v1.0.0",
  normalized_version: "1.0.0",
  source_type: "github",
  archive_sha256: "a".repeat(64),
  size_bytes: 128,
  review_status: "changes_requested",
  publication_status: "unpublished",
  risk_level: "medium",
  created_at: "2026-07-16T00:00:00Z",
  updated_at: "2026-07-16T00:00:00Z",
};

describe("ArtifactSubmissionPanel", () => {
  it("binds a changes-requested resubmission to the immutable prior artifact", async () => {
    const wrapper = mount(ArtifactSubmissionPanel, {
      props: { plugins: [plugin], submitting: false, supersedesArtifact: supersedes },
    });
    await flushPromises();

    expect(wrapper.text()).toContain("重新提交修订版");
    expect(wrapper.text()).toContain("保留原版本、评论和审查历史");
    const file = await chooseZip(wrapper, zipFile("repo: https://github.com/alice/demo"));
    await clickUpload(wrapper, "重新提交 ZIP");

    expect(wrapper.emitted("upload")).toEqual([
      [
        {
          pluginId: "astrbot_plugin_demo",
          file,
          supersedesArtifactId: "artifact-old",
        },
      ],
    ]);
    wrapper.unmount();
  });
  it("discards reports between targets, leaves Git mode and displays server issues", async () => {
    const zip = { ...plugin, id: "second", author: "Alice", hosting_mode: "zip" as const };
    const wrapper = mount(ArtifactSubmissionPanel, {
      props: { plugins: [plugin, zip], submitting: false, maxPluginTags: 1 },
    });
    const select = wrapper.getComponent(NSelect);
    select.vm.$emit("update:value", plugin.id);
    await flushPromises();
    await chooseZip(wrapper, zipFile("repo: https://github.com/alice/demo", "first.zip"));
    expect(wrapper.text()).toContain("本地预检通过");
    select.vm.$emit("update:value", zip.id);
    await flushPromises();
    expect(wrapper.text()).not.toContain("first.zip");
    expect(wrapper.find(".zip-upload-card__summary").exists()).toBe(false);
    select.vm.$emit("update:value", plugin.id);
    await flushPromises();
    wrapper.getComponent(NTabs).vm.$emit("update:value", "github");
    await flushPromises();
    expect(wrapper.getComponent(NTabs).props("value")).toBe("github");
    select.vm.$emit("update:value", zip.id);
    await flushPromises();
    expect(wrapper.getComponent(NTabs).props("value")).toBe("upload");
    expect(wrapper.getComponent(ZipPackageUploadCard).props("pluginId")).toBe("second");
    await chooseZip(wrapper, zipFile("tags: [one, two]"));
    expect(wrapper.text()).toContain("插件标签不能超过 1 个");
    await chooseZip(wrapper);
    await clickUpload(wrapper);
    expect(wrapper.emitted("upload")).toHaveLength(1);
    await wrapper.setProps({ uploadFailure: { pluginId: zip.id, error: diagnostics } });
    expect(wrapper.get(".zip-upload-card__issues").text()).toContain("服务端作者不匹配");
    expect(wrapper.text()).toContain("7 个文件");
    wrapper.unmount();
  });

  it("does not bind a revision to a different plugin with a matching name", async () => {
    const wrapper = mount(ArtifactSubmissionPanel, {
      props: {
        plugins: [{ ...plugin, id: "other" }],
        supersedesArtifact: supersedes,
        submitting: false,
      },
    });
    await flushPromises();
    expect(wrapper.findComponent(ZipPackageUploadCard).exists()).toBe(false);
    wrapper.unmount();
  });
});
