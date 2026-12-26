import type { User } from "@/types";

export function submissionBlockReason(user: User | null, enabled?: boolean): string {
  const until = user?.muted_until;
  if (until && Date.parse(until) > Date.now()) {
    return `当前账号已被禁言，原因：${user.muted_reason || "未注明"}，截止时间：${new Date(until).toLocaleString()}。`;
  }
  return enabled === false ? "当前站点已暂停插件提交。" : "";
}
