import type { Plugin } from "@/types";
import { getPluginCategoryLabel, normalizePluginTags } from "@/stores/plugins";

export const MAX_SEARCH_QUERY_LENGTH = 128;
export const MAX_QUICK_TERMS = 12;
export const MAX_QUICK_DESC_CHARS = 400;

export function quickSearchPlugins(
  plugins: readonly Plugin[],
  rawQuery: string,
): Map<Plugin, number> {
  const scores = new Map<Plugin, number>();
  const normalizedQuery = String(rawQuery || "")
    .trim()
    .slice(0, MAX_SEARCH_QUERY_LENGTH)
    .toLowerCase();
  if (!normalizedQuery || plugins.length === 0) return scores;

  const terms = normalizedQuery.split(/\s+/).filter(Boolean).slice(0, MAX_QUICK_TERMS);
  if (terms.length === 0) return scores;

  for (const plugin of plugins) {
    const displayName = String(plugin.display_name || "")
      .trim()
      .toLowerCase();
    const name = String(plugin.name || "")
      .trim()
      .toLowerCase();
    const id = String(plugin.id || "")
      .trim()
      .toLowerCase();
    const tags = normalizePluginTags(plugin.tags).map((tag) => tag.toLowerCase());
    const mediumText = [
      plugin.short_desc,
      plugin.author,
      plugin.owner_username,
      plugin.owner_github_login,
      plugin.category,
      getPluginCategoryLabel(plugin.category),
    ]
      .filter(Boolean)
      .join(" ")
      .toLowerCase();
    const desc = String(plugin.desc || "")
      .slice(0, MAX_QUICK_DESC_CHARS)
      .toLowerCase();

    let totalScore = 0;
    let allMatched = true;

    for (const term of terms) {
      let termScore = 0;
      if (displayName === term) {
        termScore = 10;
      } else if (displayName.includes(term)) {
        termScore = 6;
      } else if (name === term || id === term) {
        termScore = 9;
      } else if (name.includes(term) || id.includes(term)) {
        termScore = 5;
      } else if (tags.some((tag) => tag === term)) {
        termScore = 4;
      } else if (tags.some((tag) => tag.includes(term))) {
        termScore = 3;
      } else if (mediumText.includes(term)) {
        termScore = 2;
      } else if (desc.includes(term)) {
        termScore = 1;
      }

      if (termScore === 0) {
        allMatched = false;
        break;
      }
      totalScore += termScore;
    }

    if (!allMatched) continue;

    if (terms.length > 1) {
      if (displayName === normalizedQuery) {
        totalScore += 10;
      } else if (displayName.includes(normalizedQuery)) {
        totalScore += 6;
      } else if (name === normalizedQuery || id === normalizedQuery) {
        totalScore += 9;
      } else if (name.includes(normalizedQuery) || id.includes(normalizedQuery)) {
        totalScore += 5;
      } else if (tags.some((tag) => tag === normalizedQuery)) {
        totalScore += 4;
      } else if (tags.some((tag) => tag.includes(normalizedQuery))) {
        totalScore += 3;
      }
    }

    scores.set(plugin, totalScore);
  }

  return scores;
}
