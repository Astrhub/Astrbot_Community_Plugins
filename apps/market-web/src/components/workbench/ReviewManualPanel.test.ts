// @vitest-environment jsdom
import { mount } from "@vue/test-utils";
import { describe, expect, it } from "vite-plus/test";
import { NCheckbox } from "naive-ui";
import ReviewManualPanel from "./ReviewManualPanel.vue";
import type { ArtifactDecision, PluginArtifact, ReviewPolicyRecord } from "@/types/artifacts";
import { createDefaultReviewPolicy } from "@/utils/reviewPolicy";

const artifact: PluginArtifact = {
  id: "artifact-1",
  plugin_id: "astrbot_plugin_demo",
  version: "1.0.0",
  normalized_version: "1.0.0",
  source_type: "github",
  archive_sha256: "a".repeat(64),
  size_bytes: 123,
  review_status: "processing_failed",
  publication_status: "unpublished",
  risk_level: "none",
  created_at: "2026-09-27T00:00:00Z",
  updated_at: "2026-09-27T00:00:00Z",
};

function setup() {
  return mount(ReviewManualPanel, {
    props: { artifact, decisions: [], isAdmin: true, busy: false, error: "" },
  });
}

describe("independent manual review", () => {
  it("allows version comments without a file anchor or successful scanner", async () => {
    const wrapper = setup();
    await wrapper.find("textarea").setValue("人工检查完成");
    const button = wrapper.findAll("button").find((node) => node.text() === "仅发表评论")!;
    await button.trigger("click");
    expect(wrapper.emitted("action")).toEqual([[{ action: "comment", reason: "人工检查完成" }]]);
    wrapper.unmount();
  });

  it("requires an opinion and confirmation before manual approval", async () => {
    const wrapper = setup();
    const button = wrapper.findAll("button").find((node) => node.text() === "评论并人工放行")!;
    expect(button.attributes("disabled")).toBeDefined();
    await wrapper.find("textarea").setValue("已核对失败项，不需要调整");
    expect(button.attributes("disabled")).toBeDefined();
    wrapper.findComponent(NCheckbox).vm.$emit("update:checked", true);
    await wrapper.vm.$nextTick();
    await button.trigger("click");
    expect(wrapper.emitted("action")).toEqual([
      [{ action: "manual_approve", reason: "已核对失败项，不需要调整" }],
    ]);
    await wrapper.setProps({ artifact: { ...artifact, id: "artifact-2" } });
    expect(button.attributes("disabled")).toBeDefined();
    wrapper.unmount();
  });

  it("renders saved opinions as text and exposes manual provenance", () => {
    const wrapper = setup();
    return wrapper
      .setProps({
        decisions: [
          {
            id: "decision-1",
            artifact_id: artifact.id,
            action: "manual_approve",
            source: "admin",
            from_status: "processing_failed",
            to_status: "approved",
            reason: "<img src=x onerror=alert(1)>",
            metadata: {},
            input_run_ids: [],
            input_fingerprints: [],
            created_at: artifact.created_at,
          } satisfies ArtifactDecision,
        ],
      })
      .then(() => {
        expect(wrapper.text()).toContain("人工批准");
        expect(wrapper.find("img").exists()).toBe(false);
        wrapper.unmount();
      });
  });

  it("blocks retry_review on incompatible policy and lets core_admin trigger policy migration", async () => {
    const activePolicy: ReviewPolicyRecord = {
      id: "policy-active-2",
      version: "policy-2026-08",
      schema_version: "1",
      status: "active",
      is_default: true,
      policy: createDefaultReviewPolicy(),
      policy_sha256: "b".repeat(64),
      base_policy_id: null,
      created_by_nickname: "core",
      validation_summary: {
        valid: true,
        schema_version: "1",
        policy_sha256: "b".repeat(64),
        readiness_checked: true,
        issues: [],
      },
      validated_at: "2026-08-01T00:00:00Z",
      activated_at: "2026-08-01T00:00:00Z",
      retired_at: null,
      created_at: "2026-08-01T00:00:00Z",
      updated_at: "2026-08-01T00:00:00Z",
    };

    const wrapper = mount(ReviewManualPanel, {
      props: {
        artifact,
        decisions: [],
        externalReview: {
          request_id: "req-legacy",
          attempt: 1,
          reviewer_id: "external-reviewer-1",
          policy_version_id: "policy-legacy",
          phase: "failed",
          request_state: "terminal",
          policy_compatible: false,
          incompatible_stages: ["clamav"],
        },
        isAdmin: true,
        isCoreAdmin: true,
        activePolicy,
        busy: false,
        error: "",
      },
    });

    expect(wrapper.text()).toContain("ClamAV（已退役）");
    expect(wrapper.text()).toContain("policy-2026-08");
    const retryBtn = wrapper
      .findAll("button")
      .find((node) => node.text() === "重跑当前提交包的自动审查")!;
    await wrapper.find("textarea").setValue("尝试重跑");
    wrapper.findComponent(NCheckbox).vm.$emit("update:checked", true);
    await wrapper.vm.$nextTick();
    expect(retryBtn.attributes("disabled")).toBeDefined();

    await wrapper.get('input[placeholder="填写策略迁移原因"]').setValue("迁移至新外部审查策略");
    const migrateBtn = wrapper
      .findAll("button")
      .find((node) => node.text() === "迁移至当前生效策略")!;
    await migrateBtn.trigger("click");
    expect(wrapper.emitted("migratePolicy")).toEqual([
      [{ targetPolicyId: "policy-active-2", reason: "迁移至新外部审查策略" }],
    ]);
    wrapper.unmount();
  });
});
