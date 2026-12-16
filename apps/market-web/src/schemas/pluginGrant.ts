import { z } from "zod";
import { requireMarketResponse } from "./plugin";
import { delegatedRepositorySchema } from "./gitRepository";

const grantIdSchema = z.string().regex(/\S/);
const grantScopeSchema = z.enum(["selected", "all_future"]);
const grantStatusSchema = z.enum(["pending", "active", "declined", "revoked", "left", "expired"]);

const grantPluginSummarySchema = z
  .object({
    id: grantIdSchema,
    name: z.string(),
    display_name: z.string(),
    status: z.enum(["pending", "listed", "unlisted"]),
    cdn_enabled: z.boolean(),
  })
  .loose();

export const pluginManagementGrantSchema = z
  .object({
    id: grantIdSchema,
    owner_user_id: grantIdSchema,
    owner_username: z.string(),
    owner_display_name: z.string(),
    owner_avatar_url: z.string(),
    grantee_user_id: grantIdSchema,
    grantee_username: z.string(),
    grantee_display_name: z.string(),
    grantee_avatar_url: z.string(),
    scope: grantScopeSchema,
    status: grantStatusSchema,
    note: z.string(),
    plugin_ids: z.array(grantIdSchema),
    plugins: z.array(grantPluginSummarySchema),
    invited_at: z.string(),
    expires_at: z.string(),
    accepted_at: z.string().nullable(),
    ended_at: z.string().nullable(),
    updated_at: z.string(),
  })
  .loose();

export const pluginManagementGrantsResponseSchema = z
  .object({
    outgoing: z.array(pluginManagementGrantSchema),
    incoming: z.array(pluginManagementGrantSchema),
  })
  .loose();

export const delegatedGrantRepositoriesResponseSchema = z
  .object({
    items: z.array(delegatedRepositorySchema),
    has_github_app_installations: z.boolean(),
  })
  .loose();

export type PluginGrantScope = z.output<typeof grantScopeSchema>;
export type PluginGrantStatus = z.output<typeof grantStatusSchema>;
export type PluginGrantPluginSummary = z.output<typeof grantPluginSummarySchema>;
export type PluginManagementGrant = z.output<typeof pluginManagementGrantSchema>;
export type PluginManagementGrantsResponse = z.output<typeof pluginManagementGrantsResponseSchema>;
export type DelegatedGrantRepositoriesResponse = z.output<
  typeof delegatedGrantRepositoriesResponseSchema
>;

export function requirePluginManagementGrant(
  raw: unknown,
  grantId?: string,
): PluginManagementGrant {
  return requireMarketResponse(
    pluginManagementGrantSchema.refine((grant) => grantId === undefined || grant.id === grantId, {
      path: ["id"],
    }),
    raw,
    "协作授权操作结果无法确认，请刷新后核对",
  );
}
