import { z } from "zod";
import { oauthProviderKeySchema } from "./site";

const repositorySchema = z
  .object({
    id: z.string().min(1),
    provider: oauthProviderKeySchema.optional(),
    name: z.string(),
    full_name: z.string(),
    repo: z.string().min(1),
    owner: z.string(),
    owner_id: z.string().optional(),
    owner_type: z.string(),
    description: z.string(),
    fork: z.boolean().optional(),
    submitted: z.boolean().optional(),
    auth_source: z.enum(["oauth", "github_app"]).optional(),
    installation_id: z.string().nullable().optional(),
  })
  .loose();

export const pluginRepositoriesResponseSchema = z
  .object({
    items: z.array(repositorySchema),
    next_page: z.number().int().positive().nullable(),
    restricted_organizations: z.array(z.string()).optional(),
  })
  .loose();

export const delegatedRepositorySchema = repositorySchema
  .extend({
    repo: z.string().trim().optional(),
    repo_url: z.string().optional(),
    owner_type: z.string().optional(),
    auth_source: z.literal("github_app").default("github_app"),
    description: z.string().nullable().optional(),
    fork: z.boolean().default(false),
    submitted: z.boolean().default(false),
  })
  .transform((item, ctx) => {
    const repo = item.repo || item.repo_url?.trim();
    if (!repo) {
      ctx.issues.push({ code: "custom", path: ["repo"], input: item });
      return z.NEVER;
    }
    return {
      ...item,
      repo,
      owner_type: item.owner_type || "User",
      description: item.description ?? "",
      installation_id: item.installation_id || null,
    };
  });

export type GithubPluginRepository = z.output<typeof repositorySchema>;
export type PluginRepositoriesResponse = z.output<typeof pluginRepositoriesResponseSchema>;
