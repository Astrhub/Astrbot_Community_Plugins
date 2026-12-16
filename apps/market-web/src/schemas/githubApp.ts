import { z } from "zod";
import { requireMarketResponse } from "./plugin";

const installationStatusSchema = z.enum(["active", "suspended", "deleted", "revoked"]);
const accountTypeSchema = z.enum(["Organization", "User"]);
const idSchema = z.string().min(1);

const installationSchema = z
  .object({
    installation_id: idSchema,
    app_id: z.string(),
    account_id: idSchema,
    account_login: z.string(),
    account_type: accountTypeSchema,
    linked_user_id: z.string().optional(),
    installed_by_github_id: z.string().optional(),
    installed_by_github_login: z.string().optional(),
    repository_selection: z.enum(["all", "selected"]),
    permissions: z.record(z.string(), z.string()).optional(),
    status: installationStatusSchema,
    revoke_reason: z.string().optional(),
    synced_at: z.string().nullable().optional(),
    revoked_at: z.string().nullable().optional(),
    created_at: z.string().optional(),
    updated_at: z.string().optional(),
  })
  .loose();

const installationRepoSchema = z
  .object({
    installation_id: idSchema,
    repo_external_id: idSchema,
    normalized_repo: z.string().min(1),
    repo_url: z.string().min(1),
    full_name: z.string().min(1),
    owner_id: idSchema,
    owner_login: z.string(),
  })
  .loose();

export const githubAppInstallationsResponseSchema = z
  .object({
    items: z.array(installationSchema),
    repositories: z.array(installationRepoSchema),
  })
  .loose();

const installationReceiptSchema = z.object({ installation: installationSchema }).loose();

export type GithubAppInstallationStatus = z.output<typeof installationStatusSchema>;
export type GithubAppAccountType = z.output<typeof accountTypeSchema>;
export type GithubAppInstallation = z.output<typeof installationSchema>;
export type GithubAppInstallationRepo = z.output<typeof installationRepoSchema>;
export type GithubAppInstallationsResponse = z.output<typeof githubAppInstallationsResponseSchema>;

export function requireGithubAppInstallation(
  raw: unknown,
  installationId: string,
): GithubAppInstallation {
  return requireMarketResponse(
    installationReceiptSchema.refine(
      (receipt) => receipt.installation.installation_id === installationId,
      { path: ["installation", "installation_id"] },
    ),
    raw,
    "GitHub App 安装操作结果无法确认，请刷新后核对",
  ).installation;
}
