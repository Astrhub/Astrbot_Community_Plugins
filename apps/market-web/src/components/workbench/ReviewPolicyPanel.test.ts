// @vitest-environment jsdom

import { flushPromises, mount } from "@vue/test-utils";
import { describe, expect, it } from "vite-plus/test";
import ReviewPolicyPanel from "./ReviewPolicyPanel.vue";
import type { ReviewOperationsResponse, ReviewPolicyRecord } from "@/types/artifacts";
import { createDefaultReviewPolicy } from "@/utils/reviewPolicy";

function policy(status: ReviewPolicyRecord["status"] = "draft"): ReviewPolicyRecord {
  return {
    id: "policy-1",
    version: "policy-v1",
    schema_version: "1",
    status,
    is_default: true,
    policy: createDefaultReviewPolicy(),
    policy_sha256: "a".repeat(64),
    base_policy_id: null,
    created_by_nickname: "core",
    validation_summary: {
      valid: status !== "draft",
      schema_version: "1",
      policy_sha256: "a".repeat(64),
      readiness_checked: true,
      issues:
        status === "draft"
          ? [{ path: "tools.runtime", code: "health_unknown", message: "Runtime unavailable" }]
          : [],
    },
    validated_at: status === "draft" ? null : "2026-07-17T00:00:00Z",
    activated_at: status === "active" ? "2026-07-17T00:00:00Z" : null,
    retired_at: status === "retired" ? "2026-07-17T00:00:00Z" : null,
    created_at: "2026-07-17T00:00:00Z",
    updated_at: "2026-07-17T00:00:00Z",
  };
}

function operations(): ReviewOperationsResponse {
  return {
    health: {
      review: {
        enabled: true,
        configured: false,
        ready: false,
        degraded: true,
        auto_approve_enabled: false,
        policy_auto_approve_enabled: false,
        auto_approve_effective: false,
        components: {},
      },
      workers: [
        {
          kind: "artifact_worker",
          status: "ready",
          ready: true,
          degraded: false,
          live_instances: 1,
          stale_instances: 0,
          capacity: 4,
          active_count: 1,
          queue_length: 0,
          last_observed_at: "2026-07-17T00:00:00Z",
          reasons: [],
        },
        {
          kind: "external_reviewer",
          status: "ready",
          ready: true,
          degraded: false,
          live_instances: 1,
          stale_instances: 0,
          capacity: 1,
          active_count: 1,
          queue_length: 3,
          last_observed_at: "2026-07-17T00:00:00Z",
          reasons: [],
        },
        {
          kind: "runtime_runner",
          status: "degraded",
          ready: false,
          degraded: true,
          live_instances: 0,
          stale_instances: 0,
          capacity: 0,
          active_count: 0,
          queue_length: 0,
          last_observed_at: null,
          reasons: ["runtime_runner_heartbeat_missing"],
        },
      ],
      tools: [
        {
          name: "policy",
          enabled: true,
          configured: true,
          ready: true,
          degraded: false,
          status: "ready",
          reasons: [],
          version: "policy-v1",
          data_updated_at: null,
          freshness: "current",
          observed_at: null,
        },
      ],
    },
    metrics: {
      available: true,
      window_started_at: "2026-07-16T00:00:00Z",
      collected_at: "2026-07-17T00:00:00Z",
      queue: [{ job_type: "static_scan", status: "queued", count: 2 }],
      stages: [
        {
          run_type: "static",
          sample_count: 4,
          failure_count: 1,
          timeout_count: 0,
          average_duration_ms: 100,
          p95_duration_ms: 180,
        },
      ],
      manual_wait: { waiting_count: 3, average_wait_seconds: 120, max_wait_seconds: 300 },
      routing: [{ action: "approve", source: "admin", count: 1 }],
      revoke: [],
    },
  };
}

function mountPanel(isCoreAdmin: boolean, item = policy(), ops?: ReviewOperationsResponse) {
  return mount(ReviewPolicyPanel, {
    props: {
      policies: [item],
      operations: isCoreAdmin ? (ops ?? operations()) : null,
      lastDiff: null,
      loading: false,
      busy: false,
      isCoreAdmin,
      error: "",
    },
    global: { stubs: { teleport: true } },
  });
}

describe("ReviewPolicyPanel", () => {
  it("keeps normal administrators on a read-only active snapshot", async () => {
    const wrapper = mountPanel(false, policy("active"));
    await flushPromises();

    expect(wrapper.text()).toContain("只读");
    expect(wrapper.text()).not.toContain("创建草稿");
    expect(wrapper.text()).not.toContain("退役");
    expect(wrapper.text()).not.toContain("config:llm-default");
  });

  it("emits typed validate and activation commands only after a reason", async () => {
    const wrapper = mountPanel(true);
    await flushPromises();
    const reason = wrapper.get('input[placeholder="变更原因"]');
    await reason.setValue("Runtime runner 已部署");
    const validate = wrapper.findAll("button").find((item) => item.text().includes("校验"));
    const activate = wrapper.findAll("button").find((item) => item.text().includes("激活"));
    await validate?.trigger("click");
    await activate?.trigger("click");

    expect(wrapper.emitted("validate")).toEqual([
      [{ policyId: "policy-1", reason: "Runtime runner 已部署" }],
    ]);
    expect(wrapper.emitted("activate")).toEqual([
      [{ policyId: "policy-1", reason: "Runtime runner 已部署" }],
    ]);
  });

  it("creates a new immutable draft while retaining hidden config references", async () => {
    const wrapper = mountPanel(true, policy("active"));
    await flushPromises();
    await wrapper.get('input[placeholder="policy-2026-07-v2"]').setValue("policy-v2");
    await flushPromises();
    const create = wrapper.findAll("button").find((item) => item.text().includes("创建草稿"));
    expect(create).toBeDefined();
    await create?.trigger("click");
    await flushPromises();

    const emitted = wrapper.emitted("create")?.[0]?.[0] as {
      version: string;
      basePolicyId: string;
      policy: ReturnType<typeof createDefaultReviewPolicy>;
    };
    expect(emitted.version).toBe("policy-v2");
    expect(emitted.basePolicyId).toBe("policy-1");
    expect(emitted.policy.llm.provider_config_ref).toBe("config:llm-default");
    expect(wrapper.text()).not.toContain("config:llm-default");
  });

  it("renders bounded worker, tool, and stage metrics", async () => {
    const wrapper = mountPanel(true, policy("active"));
    await flushPromises();

    expect(wrapper.text()).toContain("主站派发进程 (Artifact Worker)");
    expect(wrapper.text()).toContain("远端审查器 (External Reviewer)");
    expect(wrapper.text()).toContain("运行时执行器 (Runtime Runner · 历史只读)");
    expect(wrapper.text()).toContain("3 排队（排队数不计入活动执行数）");
    expect(wrapper.text()).toContain("24 小时指标");
    expect(wrapper.text()).toContain("static");
    expect(wrapper.text()).not.toContain("worker_id");
  });

  it("visually mutes fixed targets when minimum runtime mode is active", async () => {
    const item = policy("active");
    item.policy.metadata_runtime = { mode: "minimum", astrbot: "4.26.6", python: "3.12" };
    const wrapper = mountPanel(true, item);
    await flushPromises();

    expect(wrapper.get(".runtime-targets-block").classes()).toContain(
      "runtime-targets-block--inactive",
    );
    expect(wrapper.text()).toContain("最低版模式下不执行");
  });

  it("displays legacy ClamAV policies as read-only and strips retired stages from new drafts", async () => {
    const legacy = policy("retired");
    legacy.policy.required_stages = ["static", "clamav", "llm_package"];
    legacy.policy.malware.clamav = true;
    Object.assign(legacy.policy.llm, {
      enabled: true,
      model: "old",
      max_tokens: 10,
      required_files: ["main.py"],
    });
    Object.assign(legacy.policy.category, {
      enabled: true,
      model: "old",
      default_category: "utility",
    });
    const wrapper = mountPanel(true, legacy);
    await flushPromises();

    expect(wrapper.text()).toContain("已退役执行器（只读历史策略）");
    expect(wrapper.text()).toContain("ClamAV（已退役）");
    expect(wrapper.text()).not.toContain("强制阶段</h4");
    expect(wrapper.text()).toContain("强制阶段（现行外部审查）");
    expect(wrapper.findAll(".n-checkbox").map((node) => node.text())).not.toContain(
      "ClamAV（已退役）",
    );

    await wrapper.get('input[placeholder="policy-2026-07-v2"]').setValue("policy-clean-v2");
    await flushPromises();
    const create = wrapper.findAll("button").find((item) => item.text().includes("创建草稿"));
    await create?.trigger("click");
    await flushPromises();

    const emitted = wrapper.emitted("create")?.[0]?.[0] as {
      version: string;
      policy: ReturnType<typeof createDefaultReviewPolicy>;
    };
    expect(emitted.version).toBe("policy-clean-v2");
    expect(emitted.policy.malware.clamav).toBe(false);
    expect(emitted.policy.required_stages).toEqual(["static"]);
    expect(emitted.policy.llm).toMatchObject({
      enabled: false,
      model: "",
      max_tokens: 0,
      required_files: ["main.py"],
    });
    expect(emitted.policy.category).toMatchObject({
      enabled: false,
      model: "",
      default_category: "utility",
    });
    expect(emitted.policy.ocr).toEqual({ mode: "disabled", min_skip_confidence: 0.95 });
    expect(emitted.policy.egress_observation).toEqual({ enabled: false });
  });

  it("shows independent component data timestamps and pyright labels", async () => {
    const yaraUpdatedAt = "2026-12-25T01:00:00Z";
    const osvUpdatedAt = "2026-12-20T02:00:00Z";
    const pyrightUpdatedAt = "2026-12-25T03:00:00Z";
    const tool = (
      name: ReviewOperationsResponse["health"]["tools"][number]["name"],
      dataUpdatedAt: string,
      freshness: "current" | "stale" | "not_applicable",
    ): ReviewOperationsResponse["health"]["tools"][number] => ({
      name,
      enabled: true,
      configured: true,
      ready: freshness !== "stale",
      degraded: freshness === "stale",
      status: freshness === "stale" ? "degraded" : "ready",
      reasons: [],
      version: name === "pyright_typecheck" ? "1.1.405" : "v1",
      data_updated_at: dataUpdatedAt,
      freshness,
      observed_at: "2026-12-25T04:00:00Z",
    });
    const ops = operations();
    ops.health.tools = [
      tool("yara_offline", yaraUpdatedAt, "current"),
      tool("osv_dependency", osvUpdatedAt, "stale"),
      tool("pyright_typecheck", pyrightUpdatedAt, "not_applicable"),
    ];
    ops.metrics.stages = [
      {
        run_type: "pyright_typecheck",
        sample_count: 2,
        failure_count: 0,
        timeout_count: 0,
        average_duration_ms: 120,
        p95_duration_ms: 200,
      },
    ];

    const wrapper = mountPanel(true, policy("active"), ops);
    await flushPromises();

    const rows = wrapper.findAll("tbody tr");
    const yaraRow = rows.find((row) => row.text().includes("yara_offline"));
    const osvRow = rows.find((row) => row.text().includes("osv_dependency"));
    const pyrightRow = rows.find((row) => row.text().includes("pyright_typecheck"));
    expect(yaraRow).toBeDefined();
    expect(osvRow).toBeDefined();
    expect(pyrightRow).toBeDefined();
    expect(yaraRow?.text()).toContain(`数据更新：${new Date(yaraUpdatedAt).toLocaleString()}`);
    expect(yaraRow?.text()).not.toContain(new Date(osvUpdatedAt).toLocaleString());
    expect(osvRow?.text()).toContain(`数据更新：${new Date(osvUpdatedAt).toLocaleString()}`);
    expect(osvRow?.text()).not.toContain(new Date(yaraUpdatedAt).toLocaleString());
    expect(pyrightRow?.text()).toContain("Pyright 类型侧照");
    expect(pyrightRow?.text()).toContain(new Date(pyrightUpdatedAt).toLocaleString());
    expect(wrapper.text()).toContain("新鲜度与数据更新");
    expect(wrapper.findAll("h1")).toHaveLength(0);
  });
});
