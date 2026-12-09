import DOMPurify from "dompurify";
import hljs from "highlight.js";
import { config, type ToolbarNames } from "md-editor-v3";
import { isDescriptiveImageAlt } from "@/utils/announcement";

export const COMMENT_TOOLBARS: ToolbarNames[] = [
  "bold",
  "italic",
  "strikeThrough",
  "-",
  "quote",
  "unorderedList",
  "orderedList",
  "task",
  "-",
  "codeRow",
  "code",
  "link",
  "image",
  "table",
  "=",
  "preview",
  "previewOnly",
];

export const REPLY_TOOLBARS: ToolbarNames[] = [
  "bold",
  "italic",
  "strikeThrough",
  "-",
  "quote",
  "unorderedList",
  "codeRow",
  "code",
  "link",
  "image",
  "=",
  "preview",
];

const HEADING_DOWNGRADE_MAP: Record<string, string> = {
  H1: "h4",
  H2: "h5",
  H3: "h6",
};

const FORBIDDEN_COMMENT_TAGS = [
  "style",
  "script",
  "iframe",
  "object",
  "embed",
  "form",
  "button",
  "textarea",
  "select",
  "meta",
  "link",
  "base",
  "math",
  "foreignobject",
  "image",
  "use",
  "feimage",
];

const ALLOWED_SVG_GEOMETRY_TAGS = new Set([
  "path",
  "rect",
  "circle",
  "ellipse",
  "line",
  "polyline",
  "polygon",
  "g",
]);

let markdownConfigured = false;

/**
 * Bind the local highlight.js instance once so md-editor-v3 never injects external CDN assets.
 */
export function configureCommentMarkdown(): void {
  if (markdownConfigured) return;
  config({
    editorExtensions: {
      highlight: {
        instance: hljs,
      },
    },
  });
  markdownConfigured = true;
}

function isAllowedCommentImageUrl(rawSrc: string): boolean {
  const src = rawSrc.trim();
  if (!src) return false;
  try {
    const parsed = new URL(src);
    return parsed.protocol === "https:" && !parsed.username && !parsed.password;
  } catch {
    return false;
  }
}

function normalizeCommentHref(rawHref: string): { safeHref: string; external: boolean } | null {
  const href = rawHref.trim();
  if (!href) return null;
  if (href.startsWith("#")) {
    return { safeHref: href, external: false };
  }
  try {
    const parsed = new URL(href);
    if (parsed.protocol === "https:" || parsed.protocol === "http:") {
      return { safeHref: parsed.href, external: true };
    }
    if (parsed.protocol === "mailto:") {
      return { safeHref: parsed.href, external: false };
    }
    return null;
  } catch {
    return null;
  }
}

function downgradeHeadings(root: HTMLElement): void {
  for (const heading of Array.from(root.querySelectorAll("h1, h2, h3"))) {
    const nextTag = HEADING_DOWNGRADE_MAP[heading.tagName];
    if (!nextTag) continue;
    const replacement = root.ownerDocument.createElement(nextTag);
    for (const attr of Array.from(heading.attributes)) {
      if (attr.name === "id" || attr.name === "class") {
        replacement.setAttribute(attr.name, attr.value);
      }
    }
    while (heading.firstChild) {
      replacement.appendChild(heading.firstChild);
    }
    heading.replaceWith(replacement);
  }
}

function sanitizeCommentImages(root: HTMLElement): void {
  for (const image of Array.from(root.querySelectorAll("img"))) {
    const src = image.getAttribute("src") || "";
    const alt = image.getAttribute("alt") || "";
    if (!isAllowedCommentImageUrl(src) || !isDescriptiveImageAlt(alt)) {
      const figure = image.closest("figure");
      image.remove();
      if (figure && !figure.querySelector("img")) {
        figure.remove();
      }
      continue;
    }
    image.setAttribute("referrerpolicy", "no-referrer");
    image.setAttribute("loading", "lazy");
    image.setAttribute("decoding", "async");
  }
}

function sanitizeCommentLinks(root: HTMLElement): void {
  for (const anchor of Array.from(root.querySelectorAll("a"))) {
    const normalized = normalizeCommentHref(anchor.getAttribute("href") || "");
    if (!normalized) {
      anchor.removeAttribute("href");
      anchor.removeAttribute("target");
      anchor.removeAttribute("rel");
      continue;
    }
    anchor.setAttribute("href", normalized.safeHref);
    if (normalized.external) {
      anchor.setAttribute("target", "_blank");
      anchor.setAttribute("rel", "noopener noreferrer nofollow ugc");
    } else {
      anchor.removeAttribute("target");
      anchor.removeAttribute("rel");
    }
  }
}

function stripHrefAttributes(element: Element): void {
  for (const attr of Array.from(element.attributes)) {
    const name = attr.name.toLowerCase();
    if (name === "href" || name === "xlink:href" || name.endsWith(":href")) {
      element.removeAttribute(attr.name);
    }
  }
}

function sanitizeAllowedSvg(svg: SVGElement): void {
  stripHrefAttributes(svg);
  for (const child of Array.from(svg.querySelectorAll("*"))) {
    if (!ALLOWED_SVG_GEOMETRY_TAGS.has(child.tagName.toLowerCase())) {
      child.remove();
      continue;
    }
    stripHrefAttributes(child);
  }
}

function stripUnexpectedControlElements(root: HTMLElement): void {
  for (const svg of Array.from(root.querySelectorAll("svg"))) {
    if (!svg.closest(".md-editor-code-head") || !svg.classList.contains("md-editor-icon")) {
      svg.remove();
      continue;
    }
    sanitizeAllowedSvg(svg);
  }
  for (const input of Array.from(root.querySelectorAll("input"))) {
    const inputType = (input.getAttribute("type") || "").toLowerCase();
    const isTaskCheckbox = inputType === "checkbox" && Boolean(input.closest(".task-list-item"));
    const isCodeTabRadio = inputType === "radio" && Boolean(input.closest(".md-editor-code"));
    if (!isTaskCheckbox && !isCodeTabRadio) {
      input.remove();
    } else if (isTaskCheckbox) {
      input.setAttribute("disabled", "");
    }
  }
}

/**
 * Sanitize rendered comment HTML and enforce image, link, and heading-level rules.
 */
export function sanitizeCommentHtml(html: string): string {
  const purified = DOMPurify.sanitize(String(html || ""), {
    USE_PROFILES: { html: true, svg: true },
    FORBID_TAGS: FORBIDDEN_COMMENT_TAGS,
    FORBID_ATTR: ["style"],
    ADD_ATTR: ["target", "rel", "referrerpolicy", "loading", "decoding", "language"],
  });

  const parsed = new DOMParser().parseFromString(purified, "text/html");
  stripUnexpectedControlElements(parsed.body);
  downgradeHeadings(parsed.body);
  sanitizeCommentImages(parsed.body);
  sanitizeCommentLinks(parsed.body);
  return parsed.body.innerHTML;
}
