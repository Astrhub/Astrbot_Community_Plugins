import DOMPurify from "dompurify";
import { Marked } from "marked";
import markedAlert from "marked-alert";
import { detectGitProvider, githubRawUrl, parseGithubRepoUrl } from "./github";

const markdownRenderer = new Marked();
markdownRenderer.use(markedAlert());

function resolveRelativeUrl(
  rawHref: string,
  repoUrl: string,
  filePath: string,
  raw: boolean,
): string {
  const clean = rawHref.trim();
  if (!clean) return "";
  if (clean.startsWith("#") || /^mailto:/i.test(clean)) return clean;
  if (clean.startsWith("//")) return `https:${clean}`;
  if (/^https?:/i.test(clean)) {
    return raw ? githubBlobToRaw(clean) || clean : clean;
  }
  if (/^[a-z][a-z\d+.-]*:/i.test(clean)) return "";

  const normalizedRepo = repoUrl.trim().replace(/\/+$/, "");
  if (!normalizedRepo) return "";
  const provider = detectGitProvider(normalizedRepo);
  const baseDir = filePath.split("/").slice(0, -1).join("/");
  const cleanRel = normalizeRelativePath(clean.startsWith("/") ? "" : baseDir, clean);
  if (!cleanRel) return normalizedRepo;
  const encodedRel = cleanRel.split("/").map(encodeURIComponent).join("/");

  if (provider === "github") {
    const gh = parseGithubRepoUrl(normalizedRepo);
    if (gh) {
      if (raw) {
        return githubRawUrl(
          `https://raw.githubusercontent.com/${gh.owner}/${gh.repo}/HEAD/${encodedRel}`,
        );
      }
      return `https://github.com/${gh.owner}/${gh.repo}/blob/HEAD/${encodedRel}`;
    }
  }
  if (provider === "gitlab") {
    return `${normalizedRepo}/-/${raw ? "raw" : "blob"}/HEAD/${encodedRel}`;
  }
  if (provider === "gitea") {
    return `${normalizedRepo}/${raw ? "raw" : "src"}/branch/main/${encodedRel}`;
  }
  return `${normalizedRepo}/${raw ? "raw" : "blob"}/master/${encodedRel}`;
}

function githubBlobToRaw(url: string): string {
  try {
    const parsed = new URL(url);
    if (parsed.hostname.toLowerCase() !== "github.com") return "";
    const parts = parsed.pathname.split("/").filter(Boolean);
    if (parts.length >= 5 && parts[2] === "blob") {
      const [owner, repo, , branch, ...rest] = parts;
      return githubRawUrl(
        `https://raw.githubusercontent.com/${owner}/${repo}/${branch}/${rest.join("/")}`,
      );
    }
  } catch {
    return "";
  }
  return "";
}

function normalizeRelativePath(baseDir: string, relativePath: string): string {
  const combined = [...baseDir.split("/"), ...relativePath.split("/")];
  const stack: string[] = [];
  for (const part of combined) {
    if (!part || part === ".") continue;
    if (part === "..") {
      stack.pop();
      continue;
    }
    stack.push(part);
  }
  return stack.join("/");
}

/**
 * Render Markdown safely for plugin changelogs and release notes.
 *
 * Demotes H1 headings to H2 so the page keeps a single H1, sanitizes HTML,
 * resolves relative links against the plugin repository, and wraps code blocks
 * with a copy button.
 */
export function renderSafePluginMarkdown(
  markdown: string,
  options: { repoUrl?: string; filePath?: string } = {},
): string {
  const source = String(markdown || "");
  if (!source.trim()) return "";
  const rawHtml = markdownRenderer.parse(source, { async: false, gfm: true }) as string;
  const sanitized = DOMPurify.sanitize(rawHtml, {
    USE_PROFILES: { html: true },
    ADD_ATTR: ["target"],
  });
  const container = document.createElement("div");
  container.innerHTML = sanitized;

  container.querySelectorAll("h1").forEach((heading) => {
    const replacement = document.createElement("h2");
    for (const attr of Array.from(heading.attributes)) {
      replacement.setAttribute(attr.name, attr.value);
    }
    replacement.innerHTML = heading.innerHTML;
    heading.replaceWith(replacement);
  });

  const repoUrl = options.repoUrl || "";
  const filePath = options.filePath || "";

  container.querySelectorAll("img").forEach((image) => {
    const resolved = resolveRelativeUrl(image.getAttribute("src") || "", repoUrl, filePath, true);
    if (!resolved || !/^https?:/i.test(resolved)) {
      image.remove();
      return;
    }
    image.setAttribute("src", resolved);
    image.setAttribute("loading", "lazy");
    image.setAttribute("referrerpolicy", "no-referrer");
  });

  container.querySelectorAll("a[href]").forEach((link) => {
    const rawHref = link.getAttribute("href") || "";
    const resolved = resolveRelativeUrl(rawHref, repoUrl, filePath, false);
    if (!resolved) {
      link.removeAttribute("href");
      return;
    }
    link.setAttribute("href", resolved);
    if (!resolved.startsWith("#") && !/^mailto:/i.test(resolved)) {
      link.setAttribute("target", "_blank");
      link.setAttribute("rel", "noopener noreferrer");
    }
  });

  container.querySelectorAll("pre").forEach((pre) => {
    if (
      !pre.querySelector("code") ||
      pre.parentElement?.classList.contains("markdown-code-block")
    ) {
      return;
    }
    const wrapper = document.createElement("div");
    wrapper.className = "markdown-code-block";
    const button = document.createElement("button");
    button.type = "button";
    button.className = "markdown-copy-code";
    button.dataset.copyCode = "true";
    button.textContent = "复制";
    pre.replaceWith(wrapper);
    wrapper.append(button, pre);
  });

  return container.innerHTML;
}

export function formatBytes(bytes: number | null | undefined): string {
  const value = Number(bytes || 0);
  if (!Number.isFinite(value) || value <= 0) return "";
  if (value < 1024) return `${value} B`;
  if (value < 1024 * 1024) return `${(value / 1024).toFixed(1)} KB`;
  return `${(value / (1024 * 1024)).toFixed(2)} MB`;
}

export function formatShortDate(value: string | null | undefined): string {
  const raw = String(value || "").trim();
  if (!raw) return "";
  const date = new Date(raw);
  if (Number.isNaN(date.getTime())) return raw;
  const y = date.getFullYear();
  const m = String(date.getMonth() + 1).padStart(2, "0");
  const d = String(date.getDate()).padStart(2, "0");
  return `${y}-${m}-${d}`;
}

export function formatDateTime(value: string | null | undefined): string {
  const raw = String(value || "").trim();
  if (!raw) return "";
  const date = new Date(raw);
  if (Number.isNaN(date.getTime())) return raw;
  return date.toLocaleString("zh-CN", { hour12: false });
}
