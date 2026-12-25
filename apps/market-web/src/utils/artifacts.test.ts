import { describe, expect, it } from "vite-plus/test";
import {
  isAdvisorySideRun,
  isFrameworkBaselineFinding,
  isPyrightFinding,
  isPyrightRun,
  pyrightConfigSourceLabel,
  pyrightModeLabel,
  pyrightVenvModeLabel,
  reviewRunTypeLabel,
} from "./artifacts";

describe("artifact review v1.2 helpers", () => {
  it("labels pyright runs and distinguishes non-blocking side runs from advisory checks", () => {
    expect(reviewRunTypeLabel("pyright_typecheck")).toBe("Pyright 类型侧照");
    expect(
      isAdvisorySideRun({
        type: "pyright_typecheck",
        label: "静态类型侧照（不参与审核）",
      }),
    ).toBe(true);
    expect(isAdvisorySideRun({ type: "runtime", label: "影子检查（不参与审核）" })).toBe(true);
    expect(
      isAdvisorySideRun({
        type: "runtime",
        label: "确定性检查",
        coverage: { stage_name: "runtime:shadow" },
      }),
    ).toBe(true);
    expect(isAdvisorySideRun({ type: "llm_summary", label: "自动审查建议" })).toBe(false);
    expect(isAdvisorySideRun({ type: "dependency", label: "确定性检查" })).toBe(false);
  });

  it("formats pyright mode, config source and venv fallback labels with safe fallbacks", () => {
    expect(pyrightModeLabel("basic")).toBe("basic");
    expect(pyrightModeLabel("standard")).toBe("standard");
    expect(pyrightModeLabel("strict")).toBe("strict");
    expect(pyrightModeLabel("future-mode")).toBe("future-mode");
    expect(pyrightModeLabel(undefined)).toBe("—");
    expect(pyrightModeLabel({})).toBe("—");

    expect(pyrightConfigSourceLabel("default_basic")).toBe("默认基线");
    expect(pyrightConfigSourceLabel("repo_sanitized")).toBe("仓库配置净化");
    expect(pyrightConfigSourceLabel("repo_upgraded_to_basic")).toBe("仓库 off 已提档至 basic");
    expect(pyrightConfigSourceLabel("")).toBe("—");

    expect(pyrightVenvModeLabel("runtime_venv")).toContain("复用运行时环境");
    expect(pyrightVenvModeLabel("runtime_venv")).toContain("venv");
    expect(pyrightVenvModeLabel("no_venv_fallback")).toContain("无依赖环境回退");
    expect(pyrightVenvModeLabel("no_venv_fallback")).toContain("无 venv");
    expect(pyrightVenvModeLabel(null)).toBe("—");
  });

  it("identifies pyright findings from metadata or their materialized run", () => {
    expect(isPyrightRun({ type: "pyright_typecheck" })).toBe(true);
    expect(isPyrightRun({ type: "static", label: "静态类型侧照（不参与审核）" })).toBe(true);
    expect(isPyrightRun({ type: "static", coverage: { stage_name: "pyright_typecheck" } })).toBe(
      true,
    );
    expect(isPyrightRun({ type: "static" })).toBe(false);

    expect(isPyrightFinding({ metadata: { check_id: "pyright_typecheck" } })).toBe(true);
    expect(isPyrightFinding({ metadata: { advisory_side_check: true } })).toBe(true);
    expect(
      isPyrightFinding(
        { metadata: {} },
        { type: "pyright_typecheck", label: "静态类型侧照（不参与审核）" },
      ),
    ).toBe(true);
    expect(
      isPyrightFinding({ metadata: { check_id: "osv_dependency" } }, { type: "dependency" }),
    ).toBe(false);
    expect(isPyrightFinding({}, null)).toBe(false);
  });

  it("identifies framework baseline dependency findings without matching plugin dependencies", () => {
    expect(
      isFrameworkBaselineFinding({
        source: "dependency",
        metadata: { origin: "framework", framework_baseline: true },
      }),
    ).toBe(true);
    expect(isFrameworkBaselineFinding({ metadata: { origin: "framework" } })).toBe(true);
    expect(
      isFrameworkBaselineFinding({
        source: "dependency",
        metadata: { framework_baseline: true },
      }),
    ).toBe(true);
    expect(
      isFrameworkBaselineFinding({
        source: "dependency",
        correlation: { dependency: { origin: "framework" } },
      }),
    ).toBe(true);
    expect(
      isFrameworkBaselineFinding({
        source: "static",
        metadata: { origin: "framework" },
      }),
    ).toBe(false);
    expect(
      isFrameworkBaselineFinding({
        source: "dependency",
        metadata: { origin: "plugin" },
      }),
    ).toBe(false);
    expect(isFrameworkBaselineFinding({ source: "dependency", metadata: null })).toBe(false);
  });
});
