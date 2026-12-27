import { describe, expect, it } from "vite-plus/test";
import {
  REVIEW_MODE_LABELS,
  isExternalReviewMode,
  resolveReviewMode,
  reviewModeDescription,
} from "./reviewMode";

describe("review mode", () => {
  it("keeps the three site modes and their user-facing descriptions", () => {
    expect(REVIEW_MODE_LABELS).toEqual({
      off: "关闭审查",
      manual: "人工审核",
      external: "外部托管",
    });
    expect(reviewModeDescription("off")).toContain("Git+CDN");
    expect(reviewModeDescription("external")).toContain("检查清单");
  });

  it("falls back to manual without expanding the legacy Git switch to ZIP", () => {
    expect(resolveReviewMode({})).toBe("manual");
    expect(resolveReviewMode({ review_mode: "unknown" })).toBe("manual");
    expect(resolveReviewMode({ plugin_auto_approve_enabled: true })).toBe("off");
    expect(isExternalReviewMode("external")).toBe(true);
    expect(isExternalReviewMode("manual")).toBe(false);
  });
});
