import { describe, expect, it } from "vite-plus/test";
import { apiKeysResponseSchema, createdApiKeySchema } from "./apiKey";
import { delegatedGrantRepositoriesResponseSchema } from "./pluginGrant";

const keyMetadata = {
  id: "key-1",
  name: "Demo",
  scopes: ["market:read"],
  created_at: "2026-12-17T00:00:00Z",
  last_used_at: null,
};

const delegatedRepo = {
  id: "repo-1",
  name: "astrbot_plugin_demo",
  full_name: "owner/astrbot_plugin_demo",
  owner: "owner",
};

describe("market account response schemas", () => {
  it("keeps extension fields but never returns a plaintext key in list metadata", () => {
    const item = { ...keyMetadata, key: "test-key", future_field: true };
    expect(apiKeysResponseSchema.parse({ items: [item] }).items).toEqual([
      { ...keyMetadata, future_field: true },
    ]);
    expect(createdApiKeySchema.parse(item).key).toBe("test-key");
    expect(createdApiKeySchema.safeParse({ ...item, id: " " }).success).toBe(false);
    expect(createdApiKeySchema.safeParse({ ...item, key: " " }).success).toBe(false);
  });

  it("requires a repository URL even when the delegated response has extension fields", () => {
    const result = delegatedGrantRepositoriesResponseSchema.safeParse({
      items: [{ ...delegatedRepo, repo_url: " ", future_field: true }],
      has_github_app_installations: true,
    });
    expect(result.error?.issues.map((issue) => issue.path)).toEqual([["items", 0, "repo"]]);
  });
});
