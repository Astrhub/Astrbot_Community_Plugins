// @vitest-environment jsdom

import { mount } from "@vue/test-utils";
import { describe, expect, it } from "vite-plus/test";
import ReviewSummaryPanel from "./ReviewSummaryPanel.vue";
import type { ArtifactDetail } from "@/types/artifacts";

function detailFixture(): ArtifactDetail {
  return {
    artifact: {
      id: "artifact-summary",
      plugin_id: "astrbot_plugin_demo",
      plugin_name: "Demo",
      version: "v1.0.0",
      normalized_version: "1.0.0",
      repo_version: "v1.0.0",
      submitted_by: "submitter-only",
      plugin_repo: "https://github.com/listing-owner/demo",
      source_type: "github",
      archive_sha256: "a".repeat(64),
      size_bytes: 128,
      review_status: "pending_review",
      publication_status: "unpublished",
      risk_level: "high",
      suggested_category: "utility",
      category_confidence: 0.92,
      category_reason: "Metadata indicates an operational tool",
      review_coverage: {
        routing: {
          route: "manual_review",
          target_status: "pending_review",
          reason_codes: ["finding_requires_manual_review"],
        },
      },
      created_at: "2026-07-10T00:00:00Z",
      updated_at: "2026-07-10T00:00:00Z",
    },
    runs: [
      {
        id: "run-summary",
        artifact_id: "artifact-summary",
        type: "llm_summary",
        status: "succeeded",
        attempt: 1,
        advisory: true,
        label: "自动审查建议",
        summary: "建议人工检查网络访问",
        model: "review-model",
        tool_name: "structured-llm",
        tool_version: "llm-v1",
        coverage: { outcome: "completed", stage_name: "llm_summary" },
        created_at: "2026-07-10T00:00:00Z",
      },
    ],
    findings: [
      {
        id: "finding-summary",
        artifact_id: "artifact-summary",
        run_id: "run-summary",
        fingerprint: "network-risk",
        severity: "high",
        message: "可能存在未说明的网络访问",
        status: "open",
        source: "llm",
        deterministic: false,
        advisory: true,
        label: "自动审查建议",
        version: 1,
        created_at: "2026-07-10T00:00:00Z",
      },
    ],
    decisions: [],
  };
}

describe("ReviewSummaryPanel", () => {
  it("distinguishes an unverified shadow baseline from a tested minimum without duplicating the version", () => {
    const detail = detailFixture();
    detail.runs[0]!.astrbot_version = "4.30.3";
    detail.runs[0]!.coverage = {
      stage_name: "runtime:shadow",
      outcome: "degraded",
      runtime_selection: { reason: "baseline", astrbot: "4.30.3" },
    };
    const wrapper = mount(ReviewSummaryPanel, { props: { detail, loading: false } });
    expect(wrapper.text()).toContain("影子检查 · 回退基线（非最低版） 4.30.3 · 平台未能验证");
    expect(wrapper.text()).not.toContain("AstrBot 4.30.3");
  });
  it("labels advisory evidence and exposes route coverage without claiming safety", () => {
    const wrapper = mount(ReviewSummaryPanel, {
      props: { detail: detailFixture(), loading: false },
    });

    expect(wrapper.text()).toContain("自动审查建议");
    expect(wrapper.text()).toContain("structured-llm llm-v1");
    expect(wrapper.text()).toContain("manual_review");
    expect(wrapper.text()).toContain("finding_requires_manual_review");
    expect(wrapper.text()).not.toContain("绝对安全");
  });

  it("places description and author last and shows one purpose above all findings", async () => {
    const detail = detailFixture();
    const description = "把群日程同步到日历";
    detail.plugin_metadata = {
      source: "precheck",
      desc: description,
      author: "日历小组",
      repo: "https://gitlab.com/tools/calendar/demo",
    };
    detail.findings.push({ ...detail.findings[0]!, id: "second-finding" });
    const wrapper = mount(ReviewSummaryPanel, { props: { detail, loading: false } });

    const rows = wrapper.get("table").findAll("tr");
    expect(rows.at(-3)?.text()).toContain("提交时间");
    const descriptionRow = rows.at(-2)!;
    expect(descriptionRow.text()).toContain("简介");
    expect(descriptionRow.get(".plugin-description").text()).toBe(description);
    expect(descriptionRow.get("small").text()).toBe("资料来源：候选包预检");
    expect(rows.at(-1)?.text()).toContain("作者");
    expect(rows.at(-1)?.text()).toContain("tools/calendar（包内署名：日历小组）");

    const card = wrapper.get(".findings-card");
    expect(card.findAll("details, article").map((item) => item.element.tagName)).toEqual([
      "DETAILS",
      "ARTICLE",
      "ARTICLE",
    ]);
    const purpose = card.get("details");
    const toggle = purpose.get("summary");
    expect(toggle.text()).toBe("插件用途");
    expect(purpose.attributes("open")).toBeUndefined();
    await toggle.trigger("click");
    expect(purpose.attributes("open")).toBeDefined();
    expect(purpose.get(".plugin-description").text()).toBe(description);
    expect(purpose.get("small").text()).toBe("资料来源：候选包预检");
    await toggle.trigger("click");
    expect(purpose.attributes("open")).toBeUndefined();
  });

  it("shows one purpose with no findings and clears it for a legacy detail", async () => {
    const detail = detailFixture();
    detail.findings = [];
    detail.plugin_metadata = {
      source: "market",
      desc: "市场登记的用途",
      author: "登记作者",
      repo: "https://github.com/listing-owner/demo",
    };
    const wrapper = mount(ReviewSummaryPanel, { props: { detail, loading: false } });
    const summary = wrapper.get("table");
    expect(summary.text()).toContain("市场登记");
    expect(summary.text()).toContain("listing-owner（登记署名：登记作者）");
    const card = wrapper.get(".findings-card");
    expect(card.text()).toContain("当前没有结构化风险命中");
    expect(card.findAll("details")).toHaveLength(1);
    const purpose = card.get("details");
    await purpose.get("summary").trigger("click");
    expect(purpose.attributes("open")).toBeDefined();
    expect(purpose.get("small").text()).toBe("资料来源：市场登记");
    expect(purpose.get(".plugin-description").text()).toBe("市场登记的用途");

    await wrapper.setProps({
      detail: { ...detailFixture(), artifact: { ...detail.artifact, id: "next-version" } },
    });
    expect(summary.text()).toContain("暂无简介");
    expect(summary.text()).toContain("暂无作者");
    expect(card.get("details").attributes("open")).toBeUndefined();
    expect(card.get(".plugin-description").text()).toBe("暂无简介");
    expect(wrapper.text()).not.toContain("市场登记");
    expect(wrapper.text()).not.toContain("listing-owner");
    expect(wrapper.text()).not.toContain("submitter-only");
  });

  it.each([
    ["", "包内作者", "包内作者"],
    ["https://github.com/Upstream/demo", "upstream", "Upstream"],
  ])("uses the package signature without duplicating the same owner: %s", (repo, author, name) => {
    const detail = detailFixture();
    detail.plugin_metadata = { source: "precheck", repo, author, desc: "测试用途" };
    const wrapper = mount(ReviewSummaryPanel, { props: { detail, loading: false } });
    const summary = wrapper.get("table");
    expect(summary.text()).toContain(name);
    expect(summary.text()).not.toContain("包内署名");
    expect(summary.text()).not.toContain("listing-owner");
    expect(summary.text()).not.toContain("submitter-only");
  });

  it("emits the structured finding instead of constructing a path client-side", async () => {
    const detail = detailFixture();
    detail.findings[0] = {
      ...detail.findings[0]!,
      file_path: "main.py",
      line_start: 12,
      line_end: 14,
    };
    const wrapper = mount(ReviewSummaryPanel, {
      props: { detail, loading: false },
    });

    await wrapper
      .findAll("button")
      .find((button) => button.text().includes("定位"))
      ?.trigger("click");

    expect(wrapper.emitted("openFinding")).toEqual([[detail.findings[0]]]);
  });

  it("renders external review queue position, timing, degradation, and policy incompatibility", () => {
    const detail = detailFixture();
    detail.external_review = {
      request_id: "req-ext-1",
      attempt: 2,
      reviewer_id: "external-reviewer-1",
      policy_version_id: "policy-legacy-1",
      phase: "degraded",
      request_state: "terminal",
      queue_position: 3,
      queued_at: "2026-07-10T00:00:00Z",
      started_at: "2026-07-10T00:01:00Z",
      last_heartbeat_at: "2026-07-10T00:02:15Z",
      finished_at: "2026-07-10T00:02:30Z",
      deadline_at: "2026-07-10T00:35:00Z",
      terminal_status: "degraded",
      terminal_reason: "sandbox_timeout",
      degradation_reasons: ["ocr_partial", "vulnerability_data_stale"],
      policy_compatible: false,
      incompatible_stages: ["clamav", "llm_package"],
    };
    detail.runs = [
      {
        id: "run-clamav",
        artifact_id: "artifact-summary",
        type: "clamav",
        status: "succeeded",
        attempt: 1,
        advisory: false,
        label: "确定性检查",
        summary: "历史 ClamAV 扫描未命中",
        tool_name: "clamscan",
        tool_version: "1.0.0",
        coverage: { target_status: "completed" },
        created_at: "2026-07-10T00:00:00Z",
      },
      {
        id: "run-archive-verify",
        artifact_id: "artifact-summary",
        type: "archive_verify",
        status: "succeeded",
        attempt: 1,
        advisory: false,
        label: "确定性检查",
        summary: "归档校验通过",
        tool_name: "archive-verify",
        tool_version: "1.2",
        coverage: { target_status: "completed" },
        created_at: "2026-07-10T00:01:00Z",
      },
      {
        id: "run-ocr",
        artifact_id: "artifact-summary",
        type: "ocr_deep_review",
        status: "failed",
        attempt: 1,
        advisory: true,
        label: "自动审查建议",
        summary: "深度推理仅部分完成",
        error_code: "ocr_partial",
        model: "ocr-reasoner",
        coverage: { target_status: "degraded" },
        created_at: "2026-07-10T00:02:00Z",
      },
    ];

    const wrapper = mount(ReviewSummaryPanel, { props: { detail, loading: false } });
    const text = wrapper.text();

    expect(text).toContain("外部审查状态");
    expect(text).toContain("降级完成");
    expect(text).toContain("第 3 位");
    expect(text).toContain("1 分 30 秒");
    expect(text).toContain("运行时沙盒超时");
    expect(text).toContain("深度推理仅部分完成");
    expect(text).toContain("漏洞库数据已过期");
    expect(text).toContain("ClamAV（已退役）");
    expect(text).toContain("LLM 包级（已退役）");
    expect(text).toContain("ClamAV 病毒扫描（历史记录）");
    expect(text).toContain("历史执行器");
    expect(text).toContain("归档完整性校验");
    expect(text).toContain("深度推理复核");
    expect(text).toContain("ocr_partial");
  });
});
