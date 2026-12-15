import { z } from "zod";

export const CACHE_VERSION = 1;

const cacheEnvelopeSchema = z.object({
  version: z.literal(CACHE_VERSION),
  savedAt: z.number(),
  value: z.unknown(),
});

const userPreviewSchema = z.object({
  username: z.string().optional(),
  public_username: z.string().optional(),
  internal_username: z.string().optional(),
  github_login: z.string().optional(),
  login: z.string().optional(),
  avatar: z.string().optional(),
  avatar_url: z.string().optional(),
  effective_avatar_url: z.string().optional(),
  avatar_backend: z.enum(["uploaded", "oauth"]).optional(),
});

export type UserPreview = z.infer<typeof userPreviewSchema>;

export interface CacheEnvelope {
  savedAt: number;
  value: unknown;
}

export function parseCacheEnvelope(raw: unknown): CacheEnvelope | null {
  const parsed = cacheEnvelopeSchema.safeParse(raw);
  if (!parsed.success) return null;
  return { savedAt: parsed.data.savedAt, value: parsed.data.value };
}

export function parseUserPreview(value: unknown): UserPreview | null {
  const parsed = userPreviewSchema.safeParse(value);
  if (!parsed.success) return null;
  const preview = parsed.data;
  const displayFields = [
    preview.username,
    preview.public_username,
    preview.internal_username,
    preview.github_login,
    preview.login,
    preview.avatar,
    preview.avatar_url,
    preview.effective_avatar_url,
  ];
  const hasDisplayContent = displayFields.some(
    (field) => typeof field === "string" && field.trim().length > 0,
  );
  return hasDisplayContent ? preview : null;
}
