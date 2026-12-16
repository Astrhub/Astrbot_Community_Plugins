import { z } from "zod";
import {
  marketCountSchema,
  marketIdSchema,
  matchesMarketId,
  parsePluginListResponse,
  requireMarketResponse,
} from "./plugin";

const authorOAuthProfileSchema = z
  .object({ provider: z.string(), login: z.string(), url: z.string() })
  .loose();

const authorPageSchema = z
  .object({
    username: z.string().trim().min(1),
    display_name: z.string(),
    bio: z.string(),
    avatar_url: z.string(),
    github_url: z.string(),
    oauth_profiles: z.array(authorOAuthProfileSchema),
    items: z.array(z.unknown()),
  })
  .loose();

export function requireAuthorPage(raw: unknown) {
  const message = "服务器返回的作者资料异常，请稍后重试";
  const data = requireMarketResponse(authorPageSchema, raw, message);
  const plugins = parsePluginListResponse(data, "作者插件列表");
  if (!plugins) throw new Error(message);
  return { ...data, items: plugins.items };
}

const announcementSchema = z
  .object({
    id: marketIdSchema,
    title: z.string(),
    body: z.string(),
    author_user_id: marketIdSchema,
    created_at: z.string(),
    updated_at: z.string(),
  })
  .loose();

// 旧本地存储的公告可能没有 updated_at。
const listedAnnouncementSchema = announcementSchema
  .partial({ updated_at: true })
  .transform((item) => ({ ...item, updated_at: item.updated_at ?? item.created_at }));

export const announcementListSchema = z
  .object({ items: z.array(listedAnnouncementSchema) })
  .loose();
export const announcementDeleteSchema = z.object({ deleted: z.literal(true) }).loose();

export function requireAnnouncement(raw: unknown, id?: string | number) {
  const schema = announcementSchema.refine((item) => matchesMarketId(item.id, id), {
    path: ["id"],
  });
  return requireMarketResponse(schema, raw, "服务器返回的公告异常，请稍后重试");
}

const relativeImageUrl = z.string().regex(/^\/(?![/\\])[^\s\\]+$/u);

export const announcementImageSchema = z
  .object({
    url: relativeImageUrl,
    content_type: z.string().startsWith("image/"),
    size_bytes: z.number().int().positive(),
    sha256: z.string().regex(/^[a-f0-9]{64}$/i),
  })
  .loose();

export const commentImageSchema = announcementImageSchema.extend({
  width: z.number().int().positive(),
  height: z.number().int().positive(),
});

const notificationSchema = z
  .object({
    id: marketIdSchema,
    user_id: marketIdSchema,
    type: z.string(),
    title: z.string(),
    body: z.string(),
    metadata: z.record(z.string(), z.unknown()),
    read: z.boolean(),
    created_at: z.string(),
  })
  .loose();

export const notificationListSchema = z
  .object({
    items: z.array(notificationSchema),
    total: marketCountSchema,
    unread_count: marketCountSchema,
    limit: z.number().int().positive(),
    offset: marketCountSchema,
  })
  .loose();

export const notificationCountSchema = z.object({ count: marketCountSchema }).loose();
export const notificationReadSchema = z.object({ updated: marketCountSchema }).loose();
export const notificationDeleteSchema = z.object({ deleted: marketCountSchema }).loose();

export type AuthorOAuthProfile = z.output<typeof authorOAuthProfileSchema>;
export type Announcement = z.output<typeof announcementSchema>;
export type AnnouncementImageUpload = z.output<typeof announcementImageSchema>;
export type AppNotification = z.output<typeof notificationSchema>;
export type CommentImageUpload = z.output<typeof commentImageSchema>;
