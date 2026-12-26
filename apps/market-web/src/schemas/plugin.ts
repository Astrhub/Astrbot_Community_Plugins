import { z } from "zod";
import type { Plugin, PluginCategory, PluginSubmissionMetadataPreview } from "@/types";

// 4.30 之前入库的分类 ID 仍可能出现在接口响应里，展示与筛选都按新分类处理。
export const LEGACY_PLUGIN_CATEGORIES: Record<string, PluginCategory> = {
  ai_tools: "ai_context",
  integrations: "integration",
  utilities: "utility",
};

export const PLUGIN_CATEGORY_VALUES = Object.freeze([
  "utility",
  "ai_context",
  "entertainment",
  "game",
  "media",
  "productivity",
  "integration",
  "platform_adapter",
  "provider_adapter",
]) as PluginCategory[];

export const normalizePluginCategory = (value: unknown): PluginCategory => {
  const category =
    typeof value === "string" || typeof value === "number" || typeof value === "boolean"
      ? String(value)
          .trim()
          .toLowerCase()
          .replace(/[\s-]+/g, "_")
      : "";
  if (!category) return "other";
  const resolved = LEGACY_PLUGIN_CATEGORIES[category] || category;
  return (PLUGIN_CATEGORY_VALUES as readonly string[]).includes(resolved)
    ? (resolved as PluginCategory)
    : "other";
};

export const normalizePluginTags = (value: unknown): string[] => {
  const rawTags: unknown[] = Array.isArray(value)
    ? value
    : typeof value === "string"
      ? value.split(/[,，、;\n]+/)
      : [];
  const tags = rawTags.map((tag) => (typeof tag === "string" ? tag.trim() : "")).filter(Boolean);
  return Array.from(new Set(tags));
};

function normalizePluginNumber(value: unknown): number {
  if (typeof value === "number") {
    return Number.isFinite(value) && value >= 0 ? value : 0;
  }
  if (typeof value === "string" && value.trim() !== "") {
    const parsed = Number(value);
    return Number.isFinite(parsed) && parsed >= 0 ? parsed : 0;
  }
  return 0;
}

export const marketIdSchema = z.union([z.string().trim().min(1), z.number().int().positive()]);
export const marketCountSchema = z.number().int().nonnegative();

export function warnMarketResponse(context: string, paths: string[]): void {
  if (import.meta.env.DEV) console.warn(`[${context}] 响应格式异常`, paths);
}

export function parseMarketResponse<S extends z.ZodType>(
  schema: S,
  raw: unknown,
  context: string,
): z.output<S> | null {
  const parsed = schema.safeParse(raw);
  if (parsed.success) return parsed.data;
  warnMarketResponse(
    context,
    parsed.error.issues.map((issue) => issue.path.join(".") || "<root>"),
  );
  return null;
}

export function requireMarketResponse<S extends z.ZodType>(
  schema: S,
  raw: unknown,
  message: string | Error,
): z.output<S> {
  const context = typeof message === "string" ? message : message.message;
  const parsed = parseMarketResponse(schema, raw, context);
  if (parsed === null) throw typeof message === "string" ? new Error(message) : message;
  return parsed;
}

export function matchesMarketId(actual: string | number, expected?: string | number): boolean {
  return expected === undefined || String(actual) === String(expected);
}

function normalizePluginId(value: unknown): string | number | null {
  if (typeof value === "string") {
    const trimmed = value.trim();
    return trimmed ? trimmed : null;
  }
  if (typeof value === "number" && Number.isInteger(value) && value > 0) {
    return value;
  }
  return null;
}

const pluginTextSchema = z
  .union([z.string(), z.number(), z.boolean()])
  .transform((value) => String(value).trim())
  .catch("");

const pluginItemSchema = z
  .object({
    id: z.unknown().optional(),
    name: pluginTextSchema,
    hosting_mode: z.enum(["git", "zip"]).optional(),
    display_name: pluginTextSchema,
    version: pluginTextSchema.transform((value) => value || "1.0.0"),
    logo: pluginTextSchema,
    tags: z
      .unknown()
      .optional()
      .transform((value) => normalizePluginTags(value)),
    category: z
      .unknown()
      .optional()
      .transform((value) => normalizePluginCategory(value)),
    stars: z
      .unknown()
      .optional()
      .transform((value) => normalizePluginNumber(value)),
    likes: z
      .unknown()
      .optional()
      .transform((value) => normalizePluginNumber(value)),
    comments_count: z
      .unknown()
      .optional()
      .transform((value) => normalizePluginNumber(value)),
    download_count: z
      .unknown()
      .optional()
      .transform((value) => normalizePluginNumber(value)),
    cdn_whitelist: z
      .unknown()
      .optional()
      .transform((value) => value === true),
    cdn_state: pluginTextSchema.optional(),
    last_error_code: pluginTextSchema.optional(),
  })
  .loose();

/** 解析单条插件记录；缺少有效标识或不是对象时返回 `null`。 */
export function parsePluginItem(raw: unknown, index: number, requireId = false): Plugin | null {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return null;
  const record = raw as Record<string, unknown>;
  const normalizedId = normalizePluginId(record.id);
  const rawName = record.name;
  const hasName = typeof rawName === "string" && rawName.trim() !== "";
  if (normalizedId === null && (requireId || !hasName)) return null;

  const parsed = pluginItemSchema.safeParse(raw);
  if (!parsed.success) return null;
  const item = parsed.data;
  const name = item.name || (normalizedId !== null ? String(normalizedId) : "");
  if (!name) return null;

  return {
    ...item,
    id: normalizedId ?? name,
    name,
    list_index: index,
  };
}

/** `/v1/plugins` 列表的解析结果。 */
export interface PluginListParseResult {
  items: Plugin[];
  droppedCount: number;
  totalCount: number;
}

const pluginItemsEnvelopeSchema = z.object({ items: z.array(z.unknown()) }).loose();
const pluginListResponseSchema = z.union([z.array(z.unknown()), pluginItemsEnvelopeSchema]);

/** 解析插件列表响应；顶层非法或原列表非空但全部损坏时返回 `null`。 */
export function parsePluginListResponse(
  raw: unknown,
  context = "plugin",
): PluginListParseResult | null {
  const parsedList = parseMarketResponse(pluginListResponseSchema, raw, context);
  if (!parsedList) return null;
  const rawItems = Array.isArray(parsedList) ? parsedList : parsedList.items;
  const items: Plugin[] = [];
  const droppedPaths: string[] = [];
  for (const [index, rawItem] of rawItems.entries()) {
    const parsed = parsePluginItem(rawItem, items.length);
    if (parsed) items.push(parsed);
    else droppedPaths.push(`items.${index}`);
  }
  if (droppedPaths.length) warnMarketResponse(context, droppedPaths);
  if (rawItems.length > 0 && items.length === 0) return null;
  return { items, droppedCount: droppedPaths.length, totalCount: rawItems.length };
}

const pluginSearchItemSchema = z
  .object({
    id: z.union([z.string().trim().min(1), z.number()]).transform(String),
    score: z.number(),
  })
  .loose();

/** 解析远程搜索响应；顶层非法或非空列表全部损坏时回退本地搜索。 */
export function parsePluginSearchResponse(raw: unknown): Map<string, number> | null {
  const context = "远程插件搜索";
  const data = parseMarketResponse(pluginItemsEnvelopeSchema, raw, context);
  if (!data) return null;

  const scores = new Map<string, number>();
  const droppedPaths: string[] = [];
  for (const [index, rawItem] of data.items.entries()) {
    const item = pluginSearchItemSchema.safeParse(rawItem);
    if (item.success) scores.set(item.data.id, item.data.score);
    else droppedPaths.push(`items.${index}`);
  }
  if (droppedPaths.length) warnMarketResponse(context, droppedPaths);
  if (data.items.length > 0 && scores.size === 0) return null;
  return scores;
}

export const adminPluginSubmissionsResponseSchema = pluginItemsEnvelopeSchema;

export const adminPluginSubmissionSchema = z
  .object({
    id: marketIdSchema,
    plugin_id: marketIdSchema.nullish(),
    status: z.string().nullish(),
    payload: z.object({}).loose().nullish().catch(undefined),
  })
  .loose();

export type Submission = z.output<typeof adminPluginSubmissionSchema>;

export const pluginPortfolioResponseSchema = z
  .object({
    items: z.array(z.unknown()),
    delegated_items: z.array(z.unknown()).nullish(),
  })
  .loose();

// 提交回执只要求带合法 id；status 仅用于提示文案，无法识别的值按空字符串处理。
const submissionReceiptSchema = z
  .object({
    id: z.unknown().refine((value) => normalizePluginId(value) !== null),
    status: pluginTextSchema.optional(),
  })
  .loose();

const submissionPreviewSchema = z
  .object({
    repo: z.string().trim().min(1),
    name: pluginTextSchema.optional(),
    display_name: pluginTextSchema.optional(),
    desc: pluginTextSchema.optional(),
    short_desc: pluginTextSchema.optional(),
    author: pluginTextSchema.optional(),
    social_link: pluginTextSchema.optional(),
    category: z
      .unknown()
      .optional()
      .transform((value) => (value === undefined ? undefined : normalizePluginCategory(value))),
    tags: z
      .unknown()
      .optional()
      .transform((value) => normalizePluginTags(value)),
  })
  .loose();

/** 解析提交回执；顶层不是对象或缺少合法 id 时返回 `null`。 */
export function parsePluginSubmissionReceipt(raw: unknown): Record<string, unknown> | null {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return null;
  const parsed = submissionReceiptSchema.safeParse(raw);
  return parsed.success ? parsed.data : null;
}

/** 解析元数据预取响应；顶层不是对象或缺少仓库地址时返回 `null`。 */
export function parsePluginSubmissionMetadataPreview(
  raw: unknown,
): PluginSubmissionMetadataPreview | null {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return null;
  const parsed = submissionPreviewSchema.safeParse(raw);
  return parsed.success ? parsed.data : null;
}
