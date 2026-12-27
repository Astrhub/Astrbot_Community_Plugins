export type SiteAction = {
  path: string;
  url: string;
  label: string;
  presentation: "button" | "text";
};

const URL_PATTERN = /https?:\/\/[^\s<>"']+/gi;
const DANGLING_LABEL =
  /^(?:查看详情|工作台|我的插件|插件详情|插件审查工作台|审查策略|审查健康|账号设置|协同管理)[：:]\s*$/gm;

export function siteOrigin(webUrl: string): string {
  return String(webUrl || "")
    .trim()
    .replace(/\/+$/, "");
}

function asciiUrlHead(rawUrl: string): string {
  const text = String(rawUrl || "");
  for (let index = 0; index < text.length; index += 1) {
    if (text.charCodeAt(index) > 0x7f) {
      return text.slice(0, index);
    }
  }
  return text;
}

function metadataText(value: unknown): string {
  return typeof value === "string" ? value.trim() : "";
}

export function describeSitePath(
  pathAndQuery: string,
): { label: string; presentation: SiteAction["presentation"] } | null {
  let pathname: string;
  let search: string;
  try {
    const parsed = new URL(pathAndQuery, "https://example.invalid");
    pathname = parsed.pathname || "/";
    search = parsed.search;
  } catch {
    return null;
  }
  if (pathname !== "/" && pathname.endsWith("/")) {
    pathname = pathname.replace(/\/+$/, "");
  }
  const params = new URLSearchParams(search);
  if (pathname === "/plugin-workbench") {
    if (["health", "policy"].includes(params.get("view") || "")) {
      return { label: "审查健康", presentation: "button" };
    }

    return { label: "插件审查工作台", presentation: "button" };
  }
  const parts = pathname.split("/");
  if (parts.length === 4 && parts[1] === "plugin" && parts[2] && parts[3]) {
    return { label: "插件详情", presentation: "button" };
  }
  if (parts.length === 3 && parts[1] === "author" && parts[2]) {
    return { label: "我的插件", presentation: "button" };
  }
  if (pathname === "/settings/personal") {
    if (params.get("section") === "collaboration") {
      return { label: "协同管理", presentation: "button" };
    }
    return { label: "账号设置", presentation: "text" };
  }
  return null;
}

export function canonicalActionPath(pathAndQuery: string): string {
  const parsed = new URL(pathAndQuery, "https://example.invalid");
  let pathname = parsed.pathname || "/";
  if (pathname !== "/" && pathname.endsWith("/")) {
    pathname = pathname.replace(/\/+$/, "");
  }
  const params = new URLSearchParams(parsed.search);
  const kept = new URLSearchParams();
  if (pathname === "/plugin-workbench") {
    const view = params.get("view");
    const artifact = params.get("artifact");
    if (view) kept.set("view", view);
    if (artifact) kept.set("artifact", artifact);
  } else if (pathname === "/settings/personal" && params.get("section") === "collaboration") {
    kept.set("section", "collaboration");
  }
  const query = kept.toString();
  return query ? `${pathname}?${query}` : pathname;
}

export function parseSiteUrl(webUrl: string, rawUrl: string): SiteAction | null {
  const origin = siteOrigin(webUrl);
  const candidate = asciiUrlHead(rawUrl)
    .trim()
    .replace(/[).,;\]。、，）】》]+$/, "");
  if (!origin || !candidate) return null;
  let parsed: URL;
  let originParsed: URL;
  try {
    parsed = new URL(candidate);
    originParsed = new URL(origin);
  } catch {
    return null;
  }
  if (parsed.protocol !== originParsed.protocol || parsed.host !== originParsed.host) {
    return null;
  }
  const described = describeSitePath(candidate);
  if (!described) return null;
  const path = canonicalActionPath(candidate);
  return {
    path,
    url: `${origin}${path}`,
    label: described.label,
    presentation: described.presentation,
  };
}

export function extractNotificationActions(
  body: string,
  webUrl: string,
  metadata?: Record<string, unknown> | null,
): { body: string; actions: SiteAction[] } {
  const actions: SiteAction[] = [];
  const seen = new Set<string>();
  const origin = siteOrigin(webUrl);
  const actionPath = metadataText(metadata?.action_path);
  const actionLabel = metadataText(metadata?.action_label);
  if (actionPath) {
    const relative = actionPath.startsWith("/") ? actionPath : `/${actionPath}`;
    const described = describeSitePath(relative);
    const path = canonicalActionPath(relative);
    const label = actionLabel || described?.label || "";
    if (label) {
      seen.add(path);
      actions.push({
        path,
        url: `${origin}${path}`,
        label,
        presentation: described?.presentation || "button",
      });
    }
  }
  let remainder = String(body || "");
  if (origin) {
    remainder = remainder.replace(URL_PATTERN, (match) => {
      const action = parseSiteUrl(webUrl, match);
      if (!action) return match;
      if (!seen.has(action.path)) {
        seen.add(action.path);
        actions.push(action);
      }
      return match.slice(asciiUrlHead(match).length);
    });
  }
  remainder = remainder
    .replace(DANGLING_LABEL, "")
    .replace(/[ \t]+\n/g, "\n")
    .replace(/\n{3,}/g, "\n\n")
    .trim();
  return { body: remainder, actions };
}
