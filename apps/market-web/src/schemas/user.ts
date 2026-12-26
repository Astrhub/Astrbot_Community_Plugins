import { z } from "zod";

export const userIdSchema = z.union([z.string().min(1), z.number().int().positive()]);

export const userRoleSchema = z.enum(["core_admin", "admin", "user"]);

/** 用户管理角色（数据库存储值）。 */
export type UserRole = z.output<typeof userRoleSchema>;

export const accountTierSchema = z.enum(["guest", "user", "developer", "admin", "core_admin"]);

/** 五级账号分层（实时推导：guest < user < developer < admin < core_admin）。 */
export type AccountTier = z.output<typeof accountTierSchema>;

export const oauthIdentitySchema = z
  .object({
    id: z.string(),
    provider: z.string(),
    instance_url: z.string(),
    provider_user_id: z.string(),
    provider_login: z.string(),
    provider_email: z.string().optional(),
    avatar_url: z.string().optional(),
    profile_url: z.string().optional(),
    rotation_status: z.string().optional(),
    expires_at: z.string().nullable().optional(),
    token_refreshed_at: z.string().nullable().optional(),
    created_at: z.string().nullable().optional(),
    updated_at: z.string().nullable().optional(),
  })
  .loose();

/** 已绑定的 OAuth 身份记录。 */
export type OAuthIdentity = z.output<typeof oauthIdentitySchema>;

export const sessionSchema = z
  .object({
    id: z.string().min(1),
    trusted: z.boolean(),
    device_label: z.string(),
    ip_address: z.string(),
    created_at: z.string(),
    last_seen_at: z.string(),
    expires_at: z.string(),
    is_current: z.boolean(),
  })
  .loose();

/** 个人账号活跃登录设备 / 信任设备会话。 */
export type UserSession = z.output<typeof sessionSchema>;

export const userSchema = z
  .object({
    id: userIdSchema,
    username: z.string().optional(),
    public_username: z.string().optional(),
    internal_username: z.string().optional(),
    login: z.string().optional(),
    github_login: z.string().optional(),
    github_name: z.string().optional(),
    bio: z.string().optional(),
    auth_source: z.string().optional(),
    role: userRoleSchema.optional(),
    account_tier: accountTierSchema.optional(),
    is_developer: z.boolean().optional(),
    has_oauth_binding: z.boolean().optional(),
    has_github_app_installation: z.boolean().optional(),
    can_submit_plugin: z.boolean().optional(),
    can_submit_zip_plugin: z.boolean().optional(),
    has_delegated_plugins: z.boolean().optional(),
    has_active_plugins: z.boolean().optional(),
    has_password: z.boolean().optional(),
    oauth_identities: z.array(oauthIdentitySchema).optional(),
    oauth_providers: z.array(z.string()).optional(),
    email: z.string().optional(),
    email_verified: z.boolean().optional(),
    email_verified_at: z.string().nullable().optional(),
    avatar: z.string().optional(),
    avatar_url: z.string().optional(),
    effective_avatar_url: z.string().optional(),
    avatar_backend: z.enum(["uploaded", "oauth"]).optional(),
    uploaded_avatar_url: z.string().optional(),
    muted_until: z.string().nullable().optional(),
    muted_by: userIdSchema.nullable().optional(),
    muted_reason: z.string().nullable().optional(),
    github_email: z.string().optional(),
    notification_email: z.string().optional(),
    notify_plugin_review: z.boolean().optional(),
    notify_comments: z.boolean().optional(),
    notify_replies: z.boolean().optional(),
    notify_likes: z.boolean().optional(),
    notify_unlist: z.boolean().optional(),
    email_notify_plugin_review: z.boolean().optional(),
    email_notify_pending_review: z.boolean().optional(),
    email_notify_comments: z.boolean().optional(),
    email_notify_replies: z.boolean().optional(),
    email_notify_likes: z.boolean().optional(),
    email_notify_unlist: z.boolean().optional(),
    created_at: z.string().optional(),
    updated_at: z.string().optional(),
  })
  .loose();

/** 当前登录用户。 */
export type User = z.output<typeof userSchema>;

export const loginResponseSchema = z
  .object({
    user: userSchema,
    session: sessionSchema,
  })
  .loose();

export const passwordChangeResponseSchema = z
  .object({
    updated: z.literal(true),
    user: userSchema,
  })
  .loose();

export const avatarResponseSchema = z
  .object({
    user: userSchema,
  })
  .loose();

export const unbindOAuthResponseSchema = z
  .object({
    revoked: z.literal(true),
    user: userSchema,
  })
  .loose();

export const emailChangeVerifyResponseSchema = z
  .object({
    changed: z.literal(true),
    user: userSchema,
  })
  .loose();

export const emailChangeRequestResponseSchema = z.union([
  z
    .object({
      accepted: z.literal(true),
      completed: z.literal(true),
      verification_required: z.literal(false),
      user: userSchema,
    })
    .loose(),
  z
    .object({
      accepted: z.literal(true),
      completed: z.literal(false),
      verification_required: z.literal(true),
      change_id: z.string().min(1),
      expires_in: z.number(),
    })
    .loose(),
]);

export type EmailChangeRequestResult = z.output<typeof emailChangeRequestResponseSchema>;

const acceptedCodeSchema = z
  .object({
    accepted: z.literal(true),
    expires_in: z.number().int().positive(),
  })
  .loose();

export const emailRegisterCodeResponseSchema = acceptedCodeSchema.extend({
  registration_id: z.string().min(1),
});

export const passwordResetCodeResponseSchema = acceptedCodeSchema.extend({
  reset_id: z.string().min(1),
});

export const passwordResetVerifyResponseSchema = z
  .object({
    reset: z.literal(true),
  })
  .loose();

export const oauthIdentitiesResponseSchema = z
  .object({
    items: z.array(oauthIdentitySchema),
    has_password: z.boolean().optional(),
    can_unbind_any: z.boolean().optional(),
  })
  .loose();

export const sessionListResponseSchema = z
  .object({
    items: z.array(sessionSchema),
  })
  .loose();

export const sessionRevokeResponseSchema = z
  .object({
    revoked: z.boolean(),
    is_current: z.boolean(),
  })
  .loose();

export const revokeOthersResponseSchema = z
  .object({
    revoked_count: z.number().int().min(0),
  })
  .loose();

export function parseUser(raw: unknown): User | null {
  const parsed = userSchema.safeParse(raw);
  return parsed.success ? parsed.data : null;
}

export function parseLoginResponse(raw: unknown): z.infer<typeof loginResponseSchema> | null {
  const parsed = loginResponseSchema.safeParse(raw);
  return parsed.success ? parsed.data : null;
}

export function parsePasswordChangeResponse(
  raw: unknown,
): z.infer<typeof passwordChangeResponseSchema> | null {
  const parsed = passwordChangeResponseSchema.safeParse(raw);
  return parsed.success ? parsed.data : null;
}

export function parseAvatarResponse(raw: unknown): z.infer<typeof avatarResponseSchema> | null {
  const parsed = avatarResponseSchema.safeParse(raw);
  return parsed.success ? parsed.data : null;
}

export function parseUnbindOAuthResponse(
  raw: unknown,
): z.infer<typeof unbindOAuthResponseSchema> | null {
  const parsed = unbindOAuthResponseSchema.safeParse(raw);
  return parsed.success ? parsed.data : null;
}

export function parseEmailChangeVerifyResponse(
  raw: unknown,
): z.infer<typeof emailChangeVerifyResponseSchema> | null {
  const parsed = emailChangeVerifyResponseSchema.safeParse(raw);
  return parsed.success ? parsed.data : null;
}

export function parseEmailChangeRequestResponse(raw: unknown): EmailChangeRequestResult | null {
  const parsed = emailChangeRequestResponseSchema.safeParse(raw);
  return parsed.success ? parsed.data : null;
}

export function parsePasswordResetVerifyResponse(
  raw: unknown,
): z.infer<typeof passwordResetVerifyResponseSchema> | null {
  const parsed = passwordResetVerifyResponseSchema.safeParse(raw);
  return parsed.success ? parsed.data : null;
}

export function parseOAuthIdentitiesResponse(
  raw: unknown,
): z.infer<typeof oauthIdentitiesResponseSchema> | null {
  const parsed = oauthIdentitiesResponseSchema.safeParse(raw);
  return parsed.success ? parsed.data : null;
}

export function parseSessionListResponse(
  raw: unknown,
): z.infer<typeof sessionListResponseSchema> | null {
  const parsed = sessionListResponseSchema.safeParse(raw);
  return parsed.success ? parsed.data : null;
}

export function parseSessionRevokeResponse(
  raw: unknown,
): z.infer<typeof sessionRevokeResponseSchema> | null {
  const parsed = sessionRevokeResponseSchema.safeParse(raw);
  return parsed.success ? parsed.data : null;
}

export function parseRevokeOthersResponse(
  raw: unknown,
): z.infer<typeof revokeOthersResponseSchema> | null {
  const parsed = revokeOthersResponseSchema.safeParse(raw);
  return parsed.success ? parsed.data : null;
}
