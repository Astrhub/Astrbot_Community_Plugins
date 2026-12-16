import { z } from "zod";
import { matchesMarketId, requireMarketResponse } from "./plugin";
import { accountTierSchema, userIdSchema, userRoleSchema, userSchema } from "./user";

export const adminUserSchema = userSchema.extend({
  role: userRoleSchema,
  email: z.string(),
  email_verified_at: z.string().nullable(),
  muted_until: z.string().nullable(),
  account_tier: accountTierSchema,
  is_developer: z.boolean(),
  has_oauth_binding: z.boolean(),
  has_github_app_installation: z.boolean(),
  has_active_plugins: z.boolean(),
  oauth_providers: z.array(z.string()),
});

export type AdminUser = z.output<typeof adminUserSchema>;

export const adminUsersResponseSchema = z.object({ items: z.array(adminUserSchema) }).loose();

export const adminUserDeleteSchema = z
  .object({
    deleted: z.boolean(),
    id: userIdSchema.optional(),
    user_id: userIdSchema.optional(),
  })
  .loose();

export function requireAdminUser(raw: unknown, userId?: string | number): AdminUser {
  return requireMarketResponse(
    adminUserSchema.refine((user) => matchesMarketId(user.id, userId), { path: ["id"] }),
    raw,
    "用户操作结果无法确认，请刷新后核对",
  );
}
