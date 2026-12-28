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
    expect(wrapper.text()).toContain("转人工复核");
    expect(wrapper.text()).toContain("有待核实的风险");
    expect(wrapper.text()).not.toContain("绝对安全");
  });

  it("keeps high OCR findings visible and separates review diagnostics from suggestions", () => {
    const detail = detailFixture();
    const run = detail.runs[0]!;
    run.type = "ocr_deep_review";
    run.coverage = { reviewed_files: 7, expected_files: 8 };
    run.diagnostics = {
      max_tokens_budget: 100000,
      diagnostic_reasons: ["dynamic_import:main.py:42"],
      cleanup: false,
    };
    detail.findings.push({ ...detail.findings[0]!, id: "medium", severity: "medium" });
    const wrapper = mount(ReviewSummaryPanel, { props: { detail, loading: false } });
    expect(wrapper.get(".advisory-findings").findAll("article")).toHaveLength(1);
    expect(wrapper.get(".findings-card .finding-item").text()).toContain("高风险");
    expect(wrapper.get(".run-diagnostics").text()).toContain("动态导入:main.py:42");
    expect(wrapper.get(".run-diagnostics").text()).toContain("清理状态：失败");
    expect(wrapper.get(".run-diagnostics").text()).toContain("7 / 8");
  });
  it("keeps manual findings expanded even when the finding is advisory", () => {
    const detail = detailFixture();
    detail.artifact.review_coverage = {
      routing: {
        route: "manual_review",
        finding_summary: { manual_count: 1 },
      },
    };
    detail.runs[0]!.type = "static";
    detail.runs[0]!.label = "确定性检查";
    detail.findings[0]!.severity = "medium";
    detail.findings[0]!.source = "static";
    detail.findings[0]!.deterministic = false;
    detail.findings[0]!.advisory = true;
    const wrapper = mount(ReviewSummaryPanel, { props: { detail, loading: false } });
    expect(wrapper.find(".advisory-findings").exists()).toBe(false);
    expect(wrapper.get(".finding-item").text()).toContain("中风险");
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
      "DETAILS",
      "ARTICLE",
      "ARTICLE",
    ]);
    const advisory = card.get(".advisory-findings");
    expect(advisory.get("summary").text()).toContain("非阻断建议（2 条");
    expect(advisory.attributes("open")).toBeUndefined();
    await advisory.get("summary").trigger("click");
    expect(advisory.attributes("open")).toBeDefined();
    expect(advisory.findAll("article")).toHaveLength(2);
    await advisory.get("summary").trigger("click");
    expect(advisory.attributes("open")).toBeUndefined();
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
    expect(text).toContain("历史排队位置");
    expect(wrapper.get(".review-progress-card").text()).not.toContain("第 3 位");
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

  function progressExternal(
    overrides: Partial<NonNullable<ArtifactDetail["external_review"]>> = {},
  ): NonNullable<ArtifactDetail["external_review"]> {
    return {
      request_id: "req-progress",
      attempt: 3,
      reviewer_id: "ext-reviewer",
      policy_version_id: "policy-1",
      phase: "queued",
      request_state: "active",
      queue_position: null,
      last_heartbeat_at: null,
      ...overrides,
    };
  }

  interface ProgressCase {
    name: string;
    status: ArtifactDetail["artifact"]["review_status"];
    externalReview?: NonNullable<ArtifactDetail["external_review"]> | null;
    label: string;
    pollText: string;
    hasPosition?: boolean;
    externalPhase?: string;
  }

  const progressCases: ProgressCase[] = [
    { name: "quarantined", status: "quarantined", label: "隔离中", pollText: "每 5 秒" },
    { name: "prechecking", status: "prechecking", label: "预检中", pollText: "每 5 秒" },
    {
      name: "scanning without external request",
      status: "scanning",
      externalReview: null,
      label: "待派发",
      pollText: "每 5 秒",
    },
    {
      name: "accepted without position or heartbeat",
      status: "scanning",
      externalReview: progressExternal(),
      label: "已受理，等待进度",
      pollText: "每 5 秒",
    },
    {
      name: "queued with position",
      status: "scanning",
      externalReview: progressExternal({ queue_position: 4 }),
      label: "排队中",
      pollText: "每 5 秒",
      hasPosition: true,
    },
    {
      name: "queued with heartbeat but no position",
      status: "scanning",
      externalReview: progressExternal({ last_heartbeat_at: "2026-07-10T00:01:00Z" }),
      label: "排队中",
      pollText: "每 5 秒",
    },
    {
      name: "running external review",
      status: "scanning",
      externalReview: progressExternal({ phase: "running" }),
      label: "执行中",
      pollText: "每 5 秒",
      externalPhase: "远端执行中",
    },
    {
      name: "terminal external request awaiting main",
      status: "scanning",
      externalReview: progressExternal({
        phase: "completed",
        request_state: "terminal",
        queue_position: 4,
      }),
      label: "等待主站处理",
      pollText: "每 5 秒",
    },
    { name: "pending review", status: "pending_review", label: "待人工审查", pollText: "每 30 秒" },
    {
      name: "processing failed",
      status: "processing_failed",
      label: "处理失败",
      pollText: "每 30 秒",
    },
    {
      name: "approved",
      status: "approved",
      externalReview: progressExternal({ queue_position: 4 }),
      label: "已批准",
      pollText: "已停止自动更新",
    },
    { name: "rejected", status: "rejected", label: "已拒绝", pollText: "已停止自动更新" },
    {
      name: "changes requested",
      status: "changes_requested",
      label: "需要修改",
      pollText: "已停止自动更新",
    },
    { name: "withdrawn", status: "withdrawn", label: "已撤回", pollText: "已停止自动更新" },
  ];

  it.each(progressCases)(
    "renders $name at the top of the summary",
    ({ status, externalReview, label, pollText, hasPosition, externalPhase }) => {
      const detail = detailFixture();
      detail.artifact.review_status = status;
      detail.external_review = externalReview ?? null;
      detail.artifact.reviewed_at = "2026-07-10T00:05:00Z";
      const wrapper = mount(ReviewSummaryPanel, { props: { detail, loading: false } });

      expect(
        wrapper
          .get(".summary-grid")
          .element.firstElementChild?.classList.contains("review-progress-card"),
      ).toBe(true);
      const card = wrapper.get(".review-progress-card").text();
      expect(card).toContain(label);
      if (externalReview) expect(card).toContain("第 3 次尝试");
      expect(card).toContain(pollText);
      if (hasPosition) {
        expect(card.match(/第\s*4\s*位/g)).toHaveLength(1);
      } else {
        expect(card).not.toMatch(/第\s*\d+\s*位/);
      }
      if (["approved", "rejected", "changes_requested", "withdrawn"].includes(status)) {
        expect(card).toContain("判定时间");
      } else {
        expect(card).not.toContain("判定时间");
      }
      if (label.includes("已受理")) {
        expect(wrapper.text()).not.toContain("远端排队中");
      }
      if (externalPhase) expect(wrapper.text()).toContain(externalPhase);
      expect(card).not.toContain("%");
      expect(wrapper.text()).not.toContain("静态扫描");
      expect(wrapper.text()).not.toContain("静默更新");
    },
  );

  it("shows progress retry alerts and keeps fatal alerts after detail cleanup", async () => {
    const wrapper = mount(ReviewSummaryPanel, {
      props: {
        detail: detailFixture(),
        loading: false,
        progressError: "审查进度更新失败：网络连接异常。已保留最近数据并自动重试。",
        progressFatal: false,
      },
    });
    const alert = wrapper.get(".review-progress-error");
    expect(alert.attributes("role")).toBe("alert");
    expect(alert.text()).toContain("网络连接异常");
    await alert.get("button").trigger("click");
    expect(wrapper.emitted("retryProgress")).toHaveLength(1);

    await wrapper.setProps({
      detail: null,
      progressFatal: true,
      progressError: "当前账号无权查看该版本（403），已停止自动刷新并清除当前版本数据。",
    });
    expect(wrapper.get(".review-progress-error").text()).toContain("403");
    expect(wrapper.find(".summary-grid").exists()).toBe(false);
  });

  it("renders pyright side-check coverage with mode, source, venv, counts and notices", async () => {
    const detail = detailFixture();
    const pyrightRun: ArtifactDetail["runs"][number] = {
      id: "run-pyright",
      artifact_id: detail.artifact.id,
      type: "pyright_typecheck",
      status: "succeeded",
      attempt: 1,
      advisory: true,
      label: "静态类型侧照（不参与审核）",
      summary: "静态类型侧照完成，仅供参考",
      tool_name: "pyright",
      tool_version: "1.1.405",
      coverage: {
        stage_name: "pyright_typecheck",
        outcome: "completed",
        complete: true,
        mode: "basic",
        config_source: "repo_upgraded_to_basic",
        venv_mode: "no_venv_fallback",
        checked_file_count: 42,
        error_count: 2,
        warning_count: 3,
        information_count: 5,
        truncated: true,
        config_warnings: ["已忽略仓库配置中的 executionEnvironments 覆盖"],
        error_code: null,
      },
      created_at: "2026-07-10T00:00:00Z",
      completed_at: "2026-07-10T00:00:05Z",
    };
    detail.runs = [pyrightRun];

    const wrapper = mount(ReviewSummaryPanel, { props: { detail, loading: false } });
    const item = wrapper.get(".run-item");
    expect(item.text()).toContain("Pyright 类型侧照");
    expect(item.text()).toContain("静态类型侧照（不参与审核）");
    expect(item.text()).not.toContain("历史执行器");
    expect(item.text()).toContain("模式 basic");
    expect(item.text()).toContain("仓库 off 已提档至 basic");
    expect(item.text()).toContain("无依赖环境回退（无 venv）");
    expect(item.text()).toContain("检查 42 个文件");
    expect(item.text()).toContain("错误 2");
    expect(item.text()).toContain("警告 3");
    expect(item.text()).toContain("提示 5");
    expect(item.get(".run-item__notice").text()).toContain("已截断");
    expect(item.get(".run-item__notice").text()).toContain("配置告警");
    expect(item.get(".run-item__notice").text()).toContain(
      "已忽略仓库配置中的 executionEnvironments 覆盖",
    );

    await wrapper.setProps({
      detail: {
        ...detail,
        runs: [
          {
            ...pyrightRun,
            coverage: {
              ...pyrightRun.coverage,
              mode: "strict",
              config_source: "default_basic",
              venv_mode: "runtime_venv",
              truncated: false,
              config_warnings: [],
            },
          },
        ],
      },
    });
    const updatedItem = wrapper.get(".run-item");
    expect(updatedItem.text()).toContain("模式 strict");
    expect(updatedItem.text()).toContain("默认基线");
    expect(updatedItem.text()).toContain("复用运行时环境（venv）");
    expect(updatedItem.find(".run-item__notice").exists()).toBe(false);
    expect(wrapper.findAll("h1")).toHaveLength(0);
  });

  it("tags framework and pyright findings without changing severity order or locate emit", async () => {
    const detail = detailFixture();
    detail.runs = [
      {
        ...detail.runs[0]!,
        id: "run-pyright",
        type: "pyright_typecheck",
        label: "静态类型侧照（不参与审核）",
        advisory: true,
      },
    ];
    const baseFinding = detail.findings[0]!;
    const criticalFinding = {
      ...baseFinding,
      id: "f-crit",
      severity: "critical" as const,
      message: "msg-f-crit",
      file_path: "main.py",
      line_start: 2,
    };
    const frameworkFinding = {
      ...baseFinding,
      id: "f-fw",
      severity: "medium" as const,
      source: "dependency",
      message: "msg-f-fw",
      file_path: "main.py",
      line_start: 20,
      metadata: { origin: "framework", framework_baseline: true },
    };
    const pluginFinding = {
      ...baseFinding,
      id: "f-pl",
      severity: "medium" as const,
      source: "dependency",
      message: "msg-f-pl",
      file_path: "main.py",
      line_start: 21,
      metadata: { origin: "plugin" },
    };
    const pyrightFinding = {
      ...baseFinding,
      id: "f-py",
      run_id: "run-pyright",
      severity: "info" as const,
      deterministic: true,
      advisory: false,
      label: "确定性检查" as const,
      message: "msg-f-py",
      file_path: "main.py",
      line_start: 8,
      line_end: 9,
      metadata: { check_id: "pyright_typecheck", advisory_side_check: true },
    };
    const fallbackPyrightFinding = {
      ...baseFinding,
      id: "f-py-run",
      run_id: "run-pyright",
      severity: "info" as const,
      message: "msg-f-py-run",
      file_path: "main.py",
    };
    detail.findings = [
      pyrightFinding,
      frameworkFinding,
      pluginFinding,
      fallbackPyrightFinding,
      criticalFinding,
    ];

    const wrapper = mount(ReviewSummaryPanel, { props: { detail, loading: false } });
    const cards = wrapper.findAll(".findings-card .finding-item");
    expect(cards.map((card) => card.text().match(/msg-\S+/)?.[0])).toEqual([
      "msg-f-crit",
      "msg-f-fw",
      "msg-f-pl",
      "msg-f-py",
      "msg-f-py-run",
    ]);
    expect(cards[1]?.text()).toContain("框架自带依赖 · 不参与阻断");
    expect(cards[2]?.text()).not.toContain("框架自带依赖 · 不参与阻断");
    expect(cards[3]?.text()).toContain("Pyright 侧照");
    expect(cards[4]?.text()).toContain("Pyright 侧照");
    expect(cards[1]?.text()).not.toContain("Pyright 侧照");

    await cards[3]!.get('button[aria-label="在文件浏览器中定位风险发现"]').trigger("click");
    expect(wrapper.emitted("openFinding")).toEqual([[pyrightFinding]]);
  });

  it("shows dependency origin counts only when coverage provides them", () => {
    const detail = detailFixture();
    const baseRun = detail.runs[0]!;
    detail.runs = [
      {
        ...baseRun,
        id: "run-dep-counted",
        type: "dependency",
        label: "确定性检查",
        advisory: false,
        coverage: {
          stage_name: "osv_dependency",
          target_status: "completed",
          framework_package_count: 50,
          plugin_package_count: 8,
          framework_vulnerability_count: 4,
          plugin_vulnerability_count: 1,
        },
      },
      {
        ...baseRun,
        id: "run-dep-legacy",
        type: "dependency",
        label: "确定性检查",
        advisory: false,
        coverage: { stage_name: "osv_dependency", target_status: "completed" },
      },
    ];

    const wrapper = mount(ReviewSummaryPanel, { props: { detail, loading: false } });
    const summaries = wrapper.findAll(".dependency-origin-summary");
    expect(summaries).toHaveLength(1);
    expect(summaries[0]?.text()).toContain("漏洞：插件 1 · 框架自带 4");
    expect(summaries[0]?.text()).toContain("依赖包：插件 8 · 框架 50");
  });

  it.each([
    [{ plugin_package_count: 8 }, "依赖包：插件 8"],
    [{ framework_package_count: 50 }, "依赖包：框架 50"],
    [{ plugin_package_count: 0 }, "依赖包：插件 0"],
    [{ framework_package_count: 0 }, "依赖包：框架 0"],
    [{ plugin_vulnerability_count: 2 }, "漏洞：插件 2"],
    [{ framework_vulnerability_count: 4 }, "漏洞：框架自带 4"],
    [{ plugin_vulnerability_count: 0 }, "漏洞：插件 0"],
    [
      { plugin_package_count: 0, framework_vulnerability_count: 0 },
      "漏洞：框架自带 0；依赖包：插件 0",
    ],
  ])("omits missing origin count sides without replacing them with zero", (coverage, expected) => {
    const detail = detailFixture();
    detail.runs = [
      {
        ...detail.runs[0]!,
        id: "run-dep-partial",
        type: "dependency",
        label: "确定性检查",
        advisory: false,
        coverage: {
          stage_name: "osv_dependency",
          target_status: "completed",
          ...coverage,
        },
      },
    ];

    const wrapper = mount(ReviewSummaryPanel, { props: { detail, loading: false } });
    const summaries = wrapper.findAll(".dependency-origin-summary");
    expect(summaries).toHaveLength(1);
    expect(summaries[0]?.text()).toBe(expected);
  });
});
