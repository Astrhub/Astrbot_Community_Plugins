import { gitOwnerProfileUrl, parseGitRepository } from "./github";

export const PROJECT_LINK_LABELS = {
  homepage: "项目主页",
  documentation: "文档",
  issues: "反馈",
  community: "社区",
} as const;

export type ProjectLinkKey = keyof typeof PROJECT_LINK_LABELS;

export const FUNDING_LINK_LABELS = {
  github: "GitHub Sponsors",
  afdian: "爱发电",
  open_collective: "Open Collective",
  buy_me_a_coffee: "Buy Me a Coffee",
  patreon: "Patreon",
  ko_fi: "Ko-fi",
} as const;

const PROJECT_LINK_KEYS: readonly ProjectLinkKey[] = [
  "homepage",
  "documentation",
  "issues",
  "community",
];
const FUNDING_LINK_KEYS = [
  "github",
  "afdian",
  "open_collective",
  "buy_me_a_coffee",
  "patreon",
  "ko_fi",
] as const;

export interface PluginCreditSource {
  author?: unknown;
  repo?: unknown;
  social_link?: unknown;
  owner_username?: unknown;
  owner_github_login?: unknown;
  contributors?: unknown;
  links?: unknown;
}

export interface PluginCreditLink {
  key: string;
  label: string;
  url: string;
}

export interface PluginCreditContributor {
  name: string;
  email: string;
  homepage: string;
}

export interface PluginCreditsView {
  publisherHandle: string;
  publisherPath: string;
  authorName: string;
  authorGitUrl: string;
  authorHomepageUrl: string;
  contributors: PluginCreditContributor[];
  projectLinks: PluginCreditLink[];
  fundingLinks: PluginCreditLink[];
}

export function pluginPublisherHandle(plugin: {
  owner_username?: unknown;
  owner_github_login?: unknown;
}): string {
  const username = typeof plugin.owner_username === "string" ? plugin.owner_username.trim() : "";
  if (username) return username;
  return typeof plugin.owner_github_login === "string" ? plugin.owner_github_login.trim() : "";
}

export function pluginPublisherPath(handle: string): string {
  const cleaned = handle.trim();
  return cleaned ? `/author/${encodeURIComponent(cleaned)}` : "";
}

export function httpsCreditUrl(value: unknown): string {
  if (typeof value !== "string") return "";
  const text = value.trim();
  if (!text) return "";
  try {
    const url = new URL(text);
    if (url.protocol !== "https:" || !url.hostname) return "";
    return text;
  } catch {
    return "";
  }
}

function normalizeHttpsUrl(value: string): string {
  try {
    const url = new URL(value.trim());
    if (url.protocol !== "https:" || !url.hostname) return "";
    const path = url.pathname.replace(/\/+$/, "");
    return `https://${url.hostname.toLowerCase()}${path}${url.search}`;
  } catch {
    return "";
  }
}

export function sameHttpsUrl(left: string, right: string): boolean {
  const a = normalizeHttpsUrl(left);
  const b = normalizeHttpsUrl(right);
  return Boolean(a && b && a === b);
}

function creditNameKey(value: string): string {
  return value.trim().toLowerCase();
}

function normalizeContributors(raw: unknown): PluginCreditContributor[] {
  if (!Array.isArray(raw)) return [];
  const contributors: PluginCreditContributor[] = [];
  const seen = new Set<string>();
  for (const item of raw) {
    if (!item || typeof item !== "object") continue;
    const record = item as Record<string, unknown>;
    if (typeof record.name !== "string" || !record.name.trim()) continue;
    const nameKey = creditNameKey(record.name);
    if (seen.has(nameKey)) continue;
    seen.add(nameKey);
    const contributor: PluginCreditContributor = {
      name: record.name.trim(),
      email: "",
      homepage: "",
    };
    if (record.contact && typeof record.contact === "object") {
      const contact = record.contact as Record<string, unknown>;
      if (typeof contact.email === "string" && contact.email.trim()) {
        contributor.email = contact.email.trim();
      }
      contributor.homepage = httpsCreditUrl(contact.homepage);
    }
    contributors.push(contributor);
  }
  return contributors;
}

function normalizeProjectLinks(rawLinks: Record<string, unknown>): PluginCreditLink[] {
  const links: PluginCreditLink[] = [];
  for (const key of PROJECT_LINK_KEYS) {
    const url = httpsCreditUrl(rawLinks[key]);
    if (!url) continue;
    links.push({ key, label: PROJECT_LINK_LABELS[key], url });
  }
  return links;
}

function fundingCustomLabel(url: string): string {
  try {
    return new URL(url).hostname || url;
  } catch {
    return url;
  }
}

function normalizeFundingLinks(rawLinks: Record<string, unknown>): PluginCreditLink[] {
  const rawFunding = rawLinks.funding;
  if (!rawFunding || typeof rawFunding !== "object" || Array.isArray(rawFunding)) return [];
  const funding = rawFunding as Record<string, unknown>;
  const links: PluginCreditLink[] = [];
  for (const key of FUNDING_LINK_KEYS) {
    const url = httpsCreditUrl(funding[key]);
    if (!url) continue;
    links.push({ key, label: FUNDING_LINK_LABELS[key], url });
  }
  if (Array.isArray(funding.custom)) {
    funding.custom.forEach((item, index) => {
      const url = httpsCreditUrl(item);
      if (!url) return;
      links.push({
        key: `custom-${index}`,
        label: fundingCustomLabel(url),
        url,
      });
    });
  }
  return links;
}

export function resolvePluginCredits(plugin: PluginCreditSource): PluginCreditsView {
  const publisherHandle = pluginPublisherHandle(plugin);
  const parsed = parseGitRepository(typeof plugin.repo === "string" ? plugin.repo : "");
  const yamlAuthor = typeof plugin.author === "string" ? plugin.author.trim() : "";
  const authorName = parsed?.owner || yamlAuthor;
  const authorGitUrl = parsed ? gitOwnerProfileUrl(parsed) : "";
  const rawLinks =
    plugin.links && typeof plugin.links === "object" && !Array.isArray(plugin.links)
      ? (plugin.links as Record<string, unknown>)
      : {};
  const projectLinks = normalizeProjectLinks(rawLinks);
  const fundingLinks = normalizeFundingLinks(rawLinks);
  const homepageUrl = projectLinks.find((link) => link.key === "homepage")?.url || "";
  const socialLink = httpsCreditUrl(plugin.social_link);
  const authorHomepageUrl =
    socialLink && !sameHttpsUrl(socialLink, authorGitUrl) && !sameHttpsUrl(socialLink, homepageUrl)
      ? socialLink
      : "";
  const authorKey = creditNameKey(authorName);
  const contributors = normalizeContributors(plugin.contributors).filter(
    (item) => !authorKey || creditNameKey(item.name) !== authorKey,
  );
  return {
    publisherHandle,
    publisherPath: pluginPublisherPath(publisherHandle),
    authorName,
    authorGitUrl,
    authorHomepageUrl,
    contributors,
    projectLinks,
    fundingLinks,
  };
}
