import DOMPurify from "dompurify";
import { Marked, type RendererObject, type Tokens } from "marked";

export const USER_BIO_MAX_LENGTH = 500;
export const AUTHOR_META_DESCRIPTION_MAX_LENGTH = 160;

const ALLOWED_BIO_TAGS = [
  "p",
  "br",
  "strong",
  "em",
  "del",
  "code",
  "ul",
  "ol",
  "li",
  "blockquote",
  "a",
];

const ALLOWED_BIO_ATTR = ["href"];

function escapeHtml(value: string): string {
  return value
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#39;");
}

const bioRenderer: RendererObject = {
  image(): string {
    return "";
  },
  html(): string {
    return "";
  },
  hr(): string {
    return "";
  },
  checkbox(): string {
    return "";
  },
  heading({ tokens }: Tokens.Heading): string {
    return `<p>${this.parser.parseInline(tokens)}</p>\n`;
  },
  code({ text }: Tokens.Code): string {
    const clean = text.trim();
    if (!clean) return "";
    return `<p>${escapeHtml(clean).replaceAll("\n", "<br>")}</p>\n`;
  },
  table(token: Tokens.Table): string {
    const rows: string[] = [];
    if (token.header.length) {
      const headerLine = token.header
        .map((cell) => this.parser.parseInline(cell.tokens).trim())
        .filter(Boolean)
        .join(" | ");
      if (headerLine) rows.push(`<p>${headerLine}</p>`);
    }
    for (const row of token.rows) {
      const line = row
        .map((cell) => this.parser.parseInline(cell.tokens).trim())
        .filter(Boolean)
        .join(" | ");
      if (line) rows.push(`<p>${line}</p>`);
    }
    return rows.join("\n");
  },
};

const bioMarkdown = new Marked();
bioMarkdown.use({ renderer: bioRenderer });

interface NormalizedBioHref {
  safeHref: string;
  external: boolean;
}

function normalizeBioHref(rawHref: string): NormalizedBioHref | null {
  const href = rawHref.trim();
  if (!href) return null;
  try {
    const parsed = new URL(href);
    if (parsed.protocol === "https:" || parsed.protocol === "http:") {
      if (parsed.username || parsed.password) return null;
      return { safeHref: parsed.href, external: true };
    }
    if (parsed.protocol === "mailto:") {
      if (!parsed.pathname.trim()) return null;
      return { safeHref: parsed.href, external: false };
    }
    return null;
  } catch {
    return null;
  }
}

function unwrapElement(element: Element): void {
  const parent = element.parentNode;
  if (!parent) return;
  while (element.firstChild) {
    parent.insertBefore(element.firstChild, element);
  }
  element.remove();
}

function pruneEmptyContainers(root: HTMLElement): void {
  for (const selector of ["p", "li", "blockquote", "ul", "ol"]) {
    for (const element of Array.from(root.querySelectorAll(selector))) {
      if (!element.textContent?.trim()) {
        element.remove();
      }
    }
  }
}

/**
 * Render basic user bio Markdown safely without images, headings, tables, code blocks, or raw HTML.
 */
export function renderSafeUserBioMarkdown(markdown: string): string {
  const source = String(markdown || "")
    .replace(/\r\n?/g, "\n")
    .trim();
  if (!source) return "";

  const rawHtml = bioMarkdown.parse(source, { async: false, gfm: true, breaks: true }) as string;
  const purified = DOMPurify.sanitize(rawHtml, {
    ALLOWED_TAGS: ALLOWED_BIO_TAGS,
    ALLOWED_ATTR: ALLOWED_BIO_ATTR,
  });

  const parsed = new DOMParser().parseFromString(purified, "text/html");
  for (const anchor of Array.from(parsed.body.querySelectorAll("a"))) {
    const normalized = normalizeBioHref(anchor.getAttribute("href") || "");
    if (!normalized) {
      unwrapElement(anchor);
      continue;
    }
    if (!anchor.textContent?.trim()) {
      anchor.remove();
      continue;
    }
    anchor.setAttribute("href", normalized.safeHref);
    if (normalized.external) {
      anchor.setAttribute("target", "_blank");
      anchor.setAttribute("rel", "noopener noreferrer nofollow ugc");
      anchor.setAttribute("data-external-bio-link", "true");
    } else {
      anchor.removeAttribute("target");
      anchor.removeAttribute("rel");
      anchor.removeAttribute("data-external-bio-link");
    }
  }

  pruneEmptyContainers(parsed.body);
  return parsed.body.innerHTML.trim();
}

function collectPlainText(node: Node, chunks: string[]): void {
  if (node.nodeType === Node.TEXT_NODE) {
    if (node.textContent) chunks.push(node.textContent);
    return;
  }
  if (node.nodeType !== Node.ELEMENT_NODE) return;
  const tag = (node as Element).tagName.toLowerCase();
  if (tag === "br") {
    chunks.push(" ");
    return;
  }
  const isBlock = tag === "p" || tag === "li" || tag === "blockquote";
  if (isBlock) chunks.push(" ");
  for (const child of Array.from(node.childNodes)) {
    collectPlainText(child, chunks);
  }
  if (isBlock) chunks.push(" ");
}

export function bioMarkdownToPlainText(markdown: string): string {
  const safeHtml = renderSafeUserBioMarkdown(markdown);
  if (!safeHtml) return "";
  const parsed = new DOMParser().parseFromString(safeHtml, "text/html");
  const chunks: string[] = [];
  collectPlainText(parsed.body, chunks);
  return chunks.join("").replace(/\s+/g, " ").trim();
}

export function truncatePlainText(
  text: string,
  maxLength = AUTHOR_META_DESCRIPTION_MAX_LENGTH,
): string {
  const clean = String(text || "").trim();
  if (clean.length <= maxLength) return clean;
  return `${clean.slice(0, Math.max(1, maxLength - 1)).trimEnd()}…`;
}

export function extractExternalBioLinkHref(event: MouseEvent): string | null {
  if (
    event.defaultPrevented ||
    event.button !== 0 ||
    event.metaKey ||
    event.ctrlKey ||
    event.shiftKey ||
    event.altKey
  ) {
    return null;
  }
  const target = event.target as Element | null;
  const link = target?.closest("a[data-external-bio-link='true']") as HTMLAnchorElement | null;
  if (!link) return null;
  const href = link.getAttribute("href") || "";
  return href || null;
}
