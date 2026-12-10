export const reportCategories = {
  malicious_behavior: "恶意行为或后门",
  privacy: "隐私或数据泄露",
  security_vulnerability: "安全漏洞",
  copyright: "侵权或抄袭",
  impersonation: "冒充或虚假宣传",
  spam: "违规内容或垃圾推广",
  other: "其他",
} as const;

export const reportStatuses = {
  pending: "待处理",
  upheld: "举报成立",
  dismissed: "不予采纳",
} as const;

export type ReportCategory = keyof typeof reportCategories;
export type ReportStatus = keyof typeof reportStatuses;
export type ResolutionStatus = Exclude<ReportStatus, "pending">;

export function checkReportText(value: string, field: "reason" | "resolution_note") {
  const minimum = field === "reason" ? 25 : 1;
  const maximum = field === "reason" ? 4000 : 2000;
  let total = 0;
  let nonBlank = 0;
  for (const character of value) {
    total++;
    if (!/[\p{White_Space}\uFEFF]/u.test(character)) nonBlank++;
  }
  let error = "";
  if (value.includes("\0")) error = "文本不能包含 U+0000。";
  else if (total > maximum) error = `原文不能超过 ${maximum} 个字符。`;
  else if (nonBlank < minimum) error = `请至少填写 ${minimum} 个非空白字符。`;
  return { total, nonBlank, error };
}
