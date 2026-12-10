import { afterEach, describe, expect, it, vi } from "vite-plus/test";
import { submitPluginReport } from "./pluginReportApi";
import { checkReportText } from "./pluginReports";

describe("plugin report text", () => {
  it("counts Unicode code points and excludes precisely White_Space and FEFF from the minimum", () => {
    const blanks =
      " \t\n\v\f\r\u0085\u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000\ufeff";
    const reason = "𠀀".repeat(24) + blanks;
    expect(checkReportText(reason, "reason")).toMatchObject({ nonBlank: 24, total: 50 });
    expect(checkReportText(reason, "reason").error).not.toBe("");
    expect(checkReportText(reason + "\u200b", "reason").error).toBe("");
    expect(checkReportText(blanks, "resolution_note").error).not.toBe("");
  });

  it.each([
    ["reason", 4000],
    ["resolution_note", 2000],
  ] as const)("validates the raw %s length and rejects NUL", (field, maximum) => {
    const atLimit = "𠀀".repeat(maximum);
    expect(checkReportText(atLimit, field).error).toBe("");
    expect(checkReportText(atLimit + " ", field).error).not.toBe("");
    expect(checkReportText("字".repeat(25) + "\0", field).error).toContain("U+0000");
  });
});

describe("report submission errors", () => {
  afterEach(() => vi.unstubAllGlobals());

  it.each([
    [401, { code: "unauthorized", error: "请登录" }, "请登录"],
    [404, { code: "plugin_not_found", error: "插件不存在或未上架" }, "插件不存在或未上架"],
    [422, { detail: [{ loc: ["body", "reason"], msg: "理由无效" }] }, "理由无效"],
  ] as const)("preserves the HTTP %i and backend message", async (status, payload, message) => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(Response.json(payload, { status })));
    await expect(
      submitPluginReport("/market", "id", "other", "字".repeat(25)),
    ).rejects.toMatchObject({
      status,
      message,
      code: "code" in payload ? payload.code : "",
    });
  });
});
