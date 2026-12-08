import type { Plugin } from "@/types";
import { getPluginCategoryLabel, normalizePluginTags } from "@/stores/plugins";

export const PLUGIN_SEARCH_SYNONYM_GROUPS: readonly (readonly string[])[] = [
  ["ai", "llm", "大模型", "人工智能", "对话", "聊天"],
  ["画图", "绘图", "生图", "绘画", "图像生成", "文生图", "sd", "flux"],
  ["表情包", "表情", "斗图", "梗图", "meme", "sticker"],
  ["群管", "群管理", "禁言", "踢人", "入群", "欢迎", "防撤回"],
  ["音乐", "点歌", "听歌", "网易云", "歌曲", "音频"],
  ["视频", "番剧", "bilibili", "b站", "哔哩哔哩", "抖音", "youtube"],
  ["天气", "气象", "预报"],
  ["翻译", "译文", "translate"],
  ["搜索", "联网", "检索", "search", "web"],
  ["记忆", "长期记忆", "知识库", "rag", "memory"],
  ["语音", "tts", "asr", "转语音", "语音合成", "配音"],
  ["签到", "打卡", "积分", "好感度", "经济"],
  ["定时", "提醒", "日程", "闹钟", "cron", "推送"],
  ["游戏", "小游戏", "抽卡", "塔罗", "占卜", "rpg"],
  ["适配器", "adapter", "平台", "协议", "qq", "telegram", "discord", "微信"],
];

interface FieldConfig {
  key: "display_name" | "name" | "tags" | "short_desc" | "author" | "category" | "desc";
  weight: number;
  b: number;
}

const SEARCH_FIELDS: readonly FieldConfig[] = [
  { key: "display_name", weight: 4.0, b: 0.75 },
  { key: "name", weight: 3.5, b: 0.75 },
  { key: "tags", weight: 3.0, b: 0.5 },
  { key: "short_desc", weight: 2.2, b: 0.75 },
  { key: "author", weight: 2.0, b: 0.5 },
  { key: "category", weight: 1.8, b: 0.5 },
  { key: "desc", weight: 1.2, b: 0.75 },
];

const BM25_K1 = 1.2;
const DIRECT_TERM_WEIGHT = 1.0;
const SYNONYM_TERM_WEIGHT = 0.45;
const PREFIX_DISCOUNT = 0.75;

const ASCII_TOKEN_RE = /[a-z0-9]+/g;
const CJK_RUN_RE = /[\u3400-\u9fff]+/g;
const PURE_CJK_RE = /^[\u3400-\u9fff]+$/;
const ASCII_PREFIX_CANDIDATE_RE = /^[a-z0-9]{2,}$/;

const zhSegmenter =
  typeof Intl !== "undefined" && typeof Intl.Segmenter === "function"
    ? new Intl.Segmenter("zh-CN", { granularity: "word" })
    : null;

interface IndexedField {
  tf: Map<string, number>;
  length: number;
}

interface IndexedDocument {
  plugin: Plugin;
  fields: Record<FieldConfig["key"], IndexedField>;
  displayNameLower: string;
  nameLower: string;
  tagsLower: string[];
  publicTextsLower: string[];
}

export interface PluginSearchIndex {
  search: (rawQuery: string) => Map<Plugin, number>;
}

function segmentCjkRun(run: string): string[] {
  if (!zhSegmenter) return [run];
  const segments: string[] = [];
  for (const part of zhSegmenter.segment(run)) {
    const value = part.segment.trim();
    if (value && part.isWordLike !== false) {
      segments.push(value);
    }
  }
  return segments.length ? segments : [run];
}

export function tokenizeDocumentText(text: string): { terms: string[]; length: number } {
  const normalized = String(text || "").toLowerCase();
  if (!normalized) return { terms: [], length: 0 };

  const terms: string[] = [];
  let length = 0;

  for (const match of normalized.matchAll(ASCII_TOKEN_RE)) {
    terms.push(match[0]);
    length += 1;
  }

  for (const match of normalized.matchAll(CJK_RUN_RE)) {
    const run = match[0];
    const segments = segmentCjkRun(run);
    length += segments.length;

    const runTerms = new Set<string>(segments);
    for (let i = 0; i < run.length; i += 1) {
      runTerms.add(run[i]!);
      if (i + 1 < run.length) {
        runTerms.add(run.slice(i, i + 2));
      }
    }
    terms.push(...runTerms);
  }

  return { terms, length };
}

export function tokenizeQueryClause(clause: string): string[] {
  const normalized = String(clause || "")
    .trim()
    .toLowerCase();
  if (!normalized) return [];

  const terms = new Set<string>();
  for (const match of normalized.matchAll(ASCII_TOKEN_RE)) {
    terms.add(match[0]);
  }

  for (const match of normalized.matchAll(CJK_RUN_RE)) {
    const run = match[0];
    if (run.length === 1) {
      terms.add(run);
      continue;
    }
    for (const seg of segmentCjkRun(run)) {
      if (seg.length >= 2) terms.add(seg);
    }
    for (let i = 0; i < run.length - 1; i += 1) {
      terms.add(run.slice(i, i + 2));
    }
  }

  return Array.from(terms);
}

const SYNONYM_LOOKUP = buildSynonymLookup();

function buildSynonymLookup(): Map<string, string[]> {
  const map = new Map<string, Set<string>>();
  for (const group of PLUGIN_SEARCH_SYNONYM_GROUPS) {
    const normalizedGroup = group.map((entry) => entry.trim().toLowerCase()).filter(Boolean);
    for (const entry of normalizedGroup) {
      let peers = map.get(entry);
      if (!peers) {
        peers = new Set<string>();
        map.set(entry, peers);
      }
      for (const peer of normalizedGroup) {
        if (peer !== entry) peers.add(peer);
      }
    }
  }

  const expanded = new Map<string, string[]>();
  for (const [entry, peers] of map) {
    const peerTokens = new Set<string>();
    for (const peer of peers) {
      if (PURE_CJK_RE.test(peer) && peer.length >= 2) {
        for (const token of tokenizeQueryClause(peer)) {
          peerTokens.add(token);
        }
      } else {
        peerTokens.add(peer);
      }
    }
    peerTokens.delete(entry);
    expanded.set(entry, Array.from(peerTokens));
  }
  return expanded;
}

function buildIndexedField(text: string): IndexedField {
  const { terms, length } = tokenizeDocumentText(text);
  const tf = new Map<string, number>();
  for (const term of terms) {
    tf.set(term, (tf.get(term) || 0) + 1);
  }
  return { tf, length };
}

function bm25TermScore(tf: number, dl: number, avgdl: number, idf: number, b: number): number {
  if (tf <= 0 || idf <= 0) return 0;
  const safeAvgdl = avgdl > 0 ? avgdl : 1;
  const norm = 1 - b + b * (dl / safeAvgdl);
  return idf * ((tf * (BM25_K1 + 1)) / (tf + BM25_K1 * norm));
}

export function createPluginSearchIndex(plugins: readonly Plugin[]): PluginSearchIndex {
  const docs: IndexedDocument[] = [];
  const docFreq = new Map<string, number>();
  const asciiVocabulary = new Set<string>();
  const fieldLengthSums: Record<FieldConfig["key"], number> = {
    display_name: 0,
    name: 0,
    tags: 0,
    short_desc: 0,
    author: 0,
    category: 0,
    desc: 0,
  };

  for (const plugin of plugins) {
    const tags = normalizePluginTags(plugin.tags);
    const categoryLabel = getPluginCategoryLabel(plugin.category);
    const displayNameText = String(plugin.display_name || "");
    const nameText = String(plugin.name || "");
    const tagsText = tags.join(" ");
    const shortDescText = String(plugin.short_desc || "");
    const authorText = [plugin.author, plugin.owner_username, plugin.owner_github_login]
      .filter(Boolean)
      .join(" ");
    const categoryText = [plugin.category, categoryLabel].filter(Boolean).join(" ");
    const descText = String(plugin.desc || "");

    const fields: Record<FieldConfig["key"], IndexedField> = {
      display_name: buildIndexedField(displayNameText),
      name: buildIndexedField(nameText),
      tags: buildIndexedField(tagsText),
      short_desc: buildIndexedField(shortDescText),
      author: buildIndexedField(authorText),
      category: buildIndexedField(categoryText),
      desc: buildIndexedField(descText),
    };

    const docTerms = new Set<string>();
    for (const config of SEARCH_FIELDS) {
      const field = fields[config.key];
      fieldLengthSums[config.key] += field.length;
      for (const term of field.tf.keys()) {
        docTerms.add(term);
        if (ASCII_PREFIX_CANDIDATE_RE.test(term)) {
          asciiVocabulary.add(term);
        }
      }
    }
    for (const term of docTerms) {
      docFreq.set(term, (docFreq.get(term) || 0) + 1);
    }

    docs.push({
      plugin,
      fields,
      displayNameLower: displayNameText.trim().toLowerCase(),
      nameLower: nameText.trim().toLowerCase(),
      tagsLower: tags.map((tag) => tag.toLowerCase()),
      publicTextsLower: [
        displayNameText,
        nameText,
        tagsText,
        shortDescText,
        authorText,
        categoryText,
        descText,
      ]
        .filter(Boolean)
        .map((item) => item.toLowerCase()),
    });
  }

  const totalDocs = docs.length;
  const avgFieldLengths: Record<FieldConfig["key"], number> = {
    display_name: totalDocs ? fieldLengthSums.display_name / totalDocs : 1,
    name: totalDocs ? fieldLengthSums.name / totalDocs : 1,
    tags: totalDocs ? fieldLengthSums.tags / totalDocs : 1,
    short_desc: totalDocs ? fieldLengthSums.short_desc / totalDocs : 1,
    author: totalDocs ? fieldLengthSums.author / totalDocs : 1,
    category: totalDocs ? fieldLengthSums.category / totalDocs : 1,
    desc: totalDocs ? fieldLengthSums.desc / totalDocs : 1,
  };
  const asciiWords = Array.from(asciiVocabulary);

  function termIdf(term: string): number {
    const df = docFreq.get(term) || 0;
    if (df <= 0) return 0;
    return Math.log(1 + (totalDocs - df + 0.5) / (df + 0.5));
  }

  function scoreSingleTerm(
    doc: IndexedDocument,
    term: string,
    termWeight: number,
    prefixCandidates: readonly string[],
  ): number {
    let total = 0;
    const exactIdf = termIdf(term);

    for (const config of SEARCH_FIELDS) {
      const field = doc.fields[config.key];
      const avgdl = avgFieldLengths[config.key];
      const exactTf = field.tf.get(term) || 0;

      if (exactTf > 0 && exactIdf > 0) {
        total +=
          config.weight *
          termWeight *
          bm25TermScore(exactTf, field.length, avgdl, exactIdf, config.b);
        continue;
      }

      if (prefixCandidates.length > 0) {
        let bestPrefixScore = 0;
        for (const candidate of prefixCandidates) {
          const prefixTf = field.tf.get(candidate) || 0;
          if (prefixTf <= 0) continue;
          const prefixIdf = termIdf(candidate);
          const candidateScore = bm25TermScore(prefixTf, field.length, avgdl, prefixIdf, config.b);
          if (candidateScore > bestPrefixScore) {
            bestPrefixScore = candidateScore;
          }
        }
        if (bestPrefixScore > 0) {
          total += config.weight * termWeight * PREFIX_DISCOUNT * bestPrefixScore;
        }
      }
    }

    return total;
  }

  function search(rawQuery: string): Map<Plugin, number> {
    const scores = new Map<Plugin, number>();
    const normalizedQuery = String(rawQuery || "")
      .trim()
      .toLowerCase();
    if (!normalizedQuery || docs.length === 0) return scores;

    const rawClauses = normalizedQuery.split(/\s+/).filter(Boolean);
    const clauseSpecs = rawClauses.map((clause) => {
      const directTerms = tokenizeQueryClause(clause);
      return {
        clause,
        directTerms,
        synonymTerms: [] as string[],
      };
    });

    const allDirectTerms = new Set<string>();
    for (const spec of clauseSpecs) {
      for (const term of spec.directTerms) {
        allDirectTerms.add(term);
      }
    }

    if (allDirectTerms.size === 0) {
      for (const doc of docs) {
        if (doc.publicTextsLower.some((text) => text.includes(normalizedQuery))) {
          scores.set(doc.plugin, 1);
        }
      }
      return scores;
    }

    const prefixLookup = new Map<string, string[]>();
    for (const spec of clauseSpecs) {
      const expanded = new Set<string>();
      for (const term of spec.directTerms) {
        if (ASCII_PREFIX_CANDIDATE_RE.test(term) && !prefixLookup.has(term)) {
          prefixLookup.set(
            term,
            asciiWords.filter((word) => word.startsWith(term) && word !== term),
          );
        }
        for (const peer of SYNONYM_LOOKUP.get(term) || []) {
          if (!allDirectTerms.has(peer)) {
            expanded.add(peer);
          }
        }
      }
      for (const peer of SYNONYM_LOOKUP.get(spec.clause) || []) {
        if (!allDirectTerms.has(peer)) {
          expanded.add(peer);
        }
      }
      spec.synonymTerms = Array.from(expanded);
    }

    const activeClauses = clauseSpecs.filter(
      (spec) => spec.directTerms.length > 0 || spec.synonymTerms.length > 0,
    );

    for (const doc of docs) {
      let totalScore = 0;
      let matchedClauses = 0;
      let directMatchedClauses = 0;

      for (const spec of activeClauses) {
        let clauseDirectScore = 0;
        for (const term of spec.directTerms) {
          clauseDirectScore += scoreSingleTerm(
            doc,
            term,
            DIRECT_TERM_WEIGHT,
            prefixLookup.get(term) || [],
          );
        }

        let clauseSynonymScore = 0;
        for (const term of spec.synonymTerms) {
          clauseSynonymScore += scoreSingleTerm(doc, term, SYNONYM_TERM_WEIGHT, []);
        }

        if (clauseDirectScore > 0 || clauseSynonymScore > 0) {
          matchedClauses += 1;
        }
        if (clauseDirectScore > 0) {
          directMatchedClauses += 1;
        }
        totalScore += clauseDirectScore + clauseSynonymScore;
      }

      if (totalScore <= 0) continue;

      if (activeClauses.length > 1) {
        totalScore *= 1 + 0.5 * (matchedClauses / activeClauses.length);
      }
      if (directMatchedClauses === activeClauses.length) {
        totalScore *= 1.25;
      }

      if (normalizedQuery.length >= 2) {
        if (doc.displayNameLower === normalizedQuery) {
          totalScore += 5.0;
        } else if (doc.displayNameLower.includes(normalizedQuery)) {
          totalScore += 3.0;
        }

        if (doc.nameLower === normalizedQuery) {
          totalScore += 4.5;
        } else if (doc.nameLower.includes(normalizedQuery)) {
          totalScore += 2.5;
        }

        if (doc.tagsLower.some((tag) => tag === normalizedQuery)) {
          totalScore += 2.0;
        } else if (doc.tagsLower.some((tag) => tag.includes(normalizedQuery))) {
          totalScore += 1.0;
        }
      }

      scores.set(doc.plugin, totalScore);
    }

    return scores;
  }

  return { search };
}
