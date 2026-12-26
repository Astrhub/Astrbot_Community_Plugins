import { z } from "zod";
import type { Plugin, User } from "@/types";
import {
  marketCountSchema,
  marketIdSchema,
  matchesMarketId,
  parsePluginItem,
  requireMarketResponse,
} from "./plugin";
import { userRoleSchema } from "./user";

const optionalText = z.string().optional();
const nullableDisplayText = z
  .string()
  .nullable()
  .transform((value) => value ?? undefined)
  .optional();

const commentFieldsSchema = z
  .object({
    id: marketIdSchema,
    plugin_id: marketIdSchema.optional(),
    user_id: marketIdSchema.optional(),
    parent_id: marketIdSchema.nullish(),
    body: z.string(),
    likes: marketCountSchema.optional(),
    muted: z.boolean().optional(),
    deleted: z.boolean().optional(),
    deleted_by: marketIdSchema.nullish(),
    deleted_at: z.string().nullish(),
    created_at: optionalText,
    public_username: nullableDisplayText,
    github_login: nullableDisplayText,
    github_name: nullableDisplayText,
    avatar_url: nullableDisplayText,
    role: userRoleSchema
      .nullable()
      .transform((value) => value ?? undefined)
      .optional(),
    floor: marketCountSchema.nullish(),
    is_admin: z.boolean().optional(),
    is_plugin_author: z.boolean().optional(),
    can_delete: z.boolean().optional(),
    liked: z.boolean().optional(),
  })
  .loose();

export type Comment = z.output<typeof commentFieldsSchema> & {
  author?: Partial<User>;
  replies?: Comment[];
};

const commentTreeSchema = commentFieldsSchema.extend({
  replies: z.array(z.lazy((): z.ZodType<Comment> => commentTreeSchema)).optional(),
});

const commentReceiptSchema = commentTreeSchema.extend({
  plugin_id: marketIdSchema,
  user_id: marketIdSchema,
  parent_id: marketIdSchema.nullable(),
  likes: marketCountSchema,
  muted: z.boolean(),
  deleted: z.boolean(),
  created_at: z.string(),
});

const commentLikeSchema = commentReceiptSchema.extend({
  liked: z.boolean(),
  is_admin: z.boolean(),
  can_delete: z.boolean(),
});

const detailStateSchema = z
  .object({
    can_manage: z.boolean(),
    management_role: z.enum(["admin", "owner", "collaborator", "none"]),
    liked: z.boolean(),
    comments: z.array(
      commentLikeSchema.extend({
        floor: z.number().int().positive(),
        is_plugin_author: z.boolean(),
      }),
    ),
  })
  .loose();

const contributorSchema = z
  .object({
    name: z.string(),
    contact: z.object({ email: optionalText, homepage: optionalText }).loose().optional(),
  })
  .loose();

const fundingSchema = z
  .object({
    github: optionalText,
    afdian: optionalText,
    open_collective: optionalText,
    buy_me_a_coffee: optionalText,
    patreon: optionalText,
    ko_fi: optionalText,
    custom: z.array(z.string()).optional(),
  })
  .loose();

const pluginLinksSchema = z
  .object({
    homepage: optionalText,
    issues: optionalText,
    documentation: optionalText,
    community: optionalText,
    funding: fundingSchema.optional(),
  })
  .loose();

// 旧记录可能没有 CDN 字段，但接口返回的状态和已出现的关键字段不能靠列表归一化修正。
const pluginReceiptSchema = z
  .object({
    id: marketIdSchema,
    status: z.enum(["pending", "listed", "unlisted"]),
    name: z.string().trim().min(1),
    display_name: optionalText,
    version: optionalText,
    repo_version: optionalText,
    published_version: optionalText,
    logo: optionalText,
    desc: optionalText,
    short_desc: optionalText,
    author: optionalText,
    repo: optionalText,
    hosting_mode: z.enum(["git", "zip"]).optional(),
    repo_provider: optionalText,
    repo_external_id: optionalText,
    normalized_repo: optionalText,
    social_link: optionalText,
    category: optionalText,
    tags: z.array(z.string()).optional(),
    stars: marketCountSchema.optional(),
    likes: marketCountSchema.optional(),
    comments_count: marketCountSchema.optional(),
    download_count: marketCountSchema.optional(),
    cdn_enabled: z.boolean().optional(),
    cdn_whitelist: z.boolean().optional(),
    cdn_generation: marketCountSchema.optional(),
    download_url: optionalText,
    owner_user_id: marketIdSchema.nullish(),
    owner_username: optionalText,
    owner_github_login: optionalText,
    canonical_path: optionalText,
    readme: optionalText,
    readme_url: optionalText,
    changelog_url: optionalText,
    astrbot_version: optionalText,
    support_platforms: z.array(z.string()).optional(),
    contributors: z.array(contributorSchema).optional(),
    links: pluginLinksSchema.optional(),
    created_at: optionalText,
    updated_at: optionalText,
    version_updated_at: optionalText,
    listed_at: nullableDisplayText,
    can_manage: detailStateSchema.shape.can_manage.optional(),
    management_role: detailStateSchema.shape.management_role.optional(),
    comments: detailStateSchema.shape.comments.optional(),
    liked: detailStateSchema.shape.liked.optional(),
  })
  .loose();

const pluginDetailSchema = pluginReceiptSchema.extend({
  ...detailStateSchema.shape,
  likes: marketCountSchema,
});
export type PluginDetail = Plugin &
  Pick<z.output<typeof pluginReceiptSchema>, "liked" | "readme"> & { comments?: Comment[] };

const adminRefreshReceiptSchema = z
  .object({ accepted: z.literal(true), plugin_id: marketIdSchema })
  .loose();

function normalizeResponsePlugin(data: { id: string | number }, message: string): Plugin {
  const plugin = parsePluginItem(data, 0);
  if (!plugin) throw new Error(message);
  return plugin;
}

export function requirePluginReceipt(
  raw: unknown,
  pluginId: string | number,
  message: string,
  cdn = false,
): Plugin {
  const schema = pluginReceiptSchema
    .refine((data) => matchesMarketId(data.id, pluginId), { path: ["id"] })
    .refine((data) => !cdn || data.cdn_enabled !== undefined, { path: ["cdn_enabled"] });
  const data = requireMarketResponse(schema, raw, message);
  return normalizeResponsePlugin(data, message);
}

export function requirePluginDetail(raw: unknown, pluginId?: string | number) {
  const message = "服务器返回的插件详情异常，请刷新后重试";
  const schema = pluginDetailSchema.refine((data) => matchesMarketId(data.id, pluginId), {
    path: ["id"],
  });
  const data = requireMarketResponse(schema, raw, message);
  return {
    ...normalizeResponsePlugin(data, message),
    comments: data.comments,
    liked: data.liked,
    can_manage: data.can_manage,
    management_role: data.management_role,
  };
}

export function requireAdminRefreshReceipt(raw: unknown, pluginId: string | number) {
  const schema = adminRefreshReceiptSchema.refine(
    (data) => matchesMarketId(data.plugin_id, pluginId),
    { path: ["plugin_id"] },
  );
  return requireMarketResponse(schema, raw, "服务器返回的刷新受理结果异常");
}

export function requireAddCommentReceipt(raw: unknown, pluginId: string | number) {
  const schema = commentReceiptSchema.refine((data) => matchesMarketId(data.plugin_id, pluginId), {
    path: ["plugin_id"],
  });
  return requireMarketResponse(schema, raw, "服务器返回的评论结果异常");
}

export function requireDeleteCommentReceipt(raw: unknown, commentId: string | number) {
  const schema = commentReceiptSchema
    .extend({ deleted: z.literal(true) })
    .refine((data) => matchesMarketId(data.id, commentId), { path: ["id"] });
  return requireMarketResponse(schema, raw, "服务器返回的评论删除结果异常");
}

export function requireCommentLikeReceipt(raw: unknown, commentId: string | number) {
  const schema = commentLikeSchema.refine((data) => matchesMarketId(data.id, commentId), {
    path: ["id"],
  });
  return requireMarketResponse(schema, raw, "服务器返回的评论点赞结果异常");
}

export const pluginReadmeResponseSchema = z
  .object({
    content: z.string(),
    source_url: z.string(),
    fetched_at: z.string(),
    cached: z.boolean(),
  })
  .loose();

const pluginReleaseEntrySchema = z
  .object({
    tag_name: z.string(),
    name: z.string(),
    body: z.string(),
    prerelease: z.boolean(),
    published_at: z.string(),
    html_url: z.string(),
    commit_sha: z.string(),
    provider: z.string(),
  })
  .loose();

export const pluginChangelogSchema = z
  .object({
    source: z.enum(["file", "releases", "none"]),
    content: z.string(),
    source_url: z.string(),
    file_path: z.string(),
    repo_url: z.string(),
    fetched_at: z.string(),
    cached: z.boolean(),
    releases: z.array(pluginReleaseEntrySchema),
    upstream_error: optionalText,
  })
  .loose();

const pluginVersionArtifactSchema = z
  .object({
    artifact_id: z.string(),
    version: z.string(),
    normalized_version: z.string(),
    published_at: z.string(),
    size_bytes: marketCountSchema,
    archive_sha256: z.string(),
    source_ref: z.string(),
    source_commit_sha: z.string(),
    download_url: z.string(),
  })
  .loose();

const pluginVersionItemSchema = z
  .object({
    version: z.string(),
    title: z.string(),
    published_at: z.string(),
    prerelease: z.boolean(),
    is_current: z.boolean(),
    sources: z.array(z.enum(["cdn", "release"])),
    cdn: pluginVersionArtifactSchema.nullable(),
    release_notes: z.string(),
    release_url: z.string(),
    commit_sha: z.string(),
  })
  .loose();

const pluginVersionCurrentSchema = z
  .object({
    version: z.string(),
    repo_version: z.string(),
    published_version: z.string(),
    cdn_enabled: z.boolean(),
    cdn_synced: z.boolean(),
    download_url: z.string(),
    version_updated_at: z.string(),
    astrbot_version: z.string(),
    support_platforms: z.array(z.string()),
  })
  .loose();

export const pluginVersionsSchema = z
  .object({
    current: pluginVersionCurrentSchema,
    items: z.array(pluginVersionItemSchema),
    total: marketCountSchema,
    cached: z.boolean(),
    fetched_at: z.string(),
    releases_error: optionalText,
  })
  .loose();

export type PluginReadmeResponse = z.output<typeof pluginReadmeResponseSchema>;
export type PluginReleaseEntry = z.output<typeof pluginReleaseEntrySchema>;
export type PluginChangelogDocument = z.output<typeof pluginChangelogSchema>;
export type PluginVersionCdnArtifact = z.output<typeof pluginVersionArtifactSchema>;
export type PluginVersionItem = z.output<typeof pluginVersionItemSchema>;
export type PluginVersionCurrentSummary = z.output<typeof pluginVersionCurrentSchema>;
export type PluginVersionsResponse = z.output<typeof pluginVersionsSchema>;
