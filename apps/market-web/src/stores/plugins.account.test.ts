// @vitest-environment jsdom

import { createPinia, disposePinia, setActivePinia } from "pinia";
import { afterEach, beforeEach, describe, expect, it, vi } from "vite-plus/test";
import { usePluginStore } from "./plugins";

const date = "2026-12-11T00:00:00Z";
const adminUser = {
  id: "user-1",
  role: "admin",
  email: "",
  email_verified_at: null,
  account_tier: "admin",
  is_developer: true,
  has_oauth_binding: false,
  has_github_app_installation: false,
  has_active_plugins: false,
  oauth_providers: [],
  muted_until: null,
  future_field: { enabled: true },
};
const grant = {
  id: "grant-1",
  owner_user_id: "user-1",
  owner_username: "owner",
  owner_display_name: "Owner",
  owner_avatar_url: "",
  grantee_user_id: "user-2",
  grantee_username: "helper",
  grantee_display_name: "Helper",
  grantee_avatar_url: "",
  scope: "selected",
  status: "pending",
  note: "",
  plugin_ids: ["plugin-1"],
  plugins: [
    {
      id: "plugin-1",
      name: "astrbot_plugin_demo",
      display_name: "Demo",
      status: "listed",
      cdn_enabled: false,
    },
  ],
  invited_at: date,
  expires_at: date,
  accepted_at: null,
  ended_at: null,
  updated_at: date,
};
const repository = {
  id: "repo-1",
  name: "astrbot_plugin_demo",
  full_name: "owner/astrbot_plugin_demo",
  owner: "owner",
  owner_id: "owner-1",
  repo_url: "https://github.com/owner/astrbot_plugin_demo",
  future_field: true,
};
const installation = {
  installation_id: "17",
  app_id: "1000",
  account_id: "22",
  account_login: "owner",
  account_type: "Organization",
  repository_selection: "selected",
  status: "active",
  synced_at: null,
  revoked_at: null,
};
const apiKey = { id: "key-1", name: "Test key", scopes: ["market:read"], created_at: date };
const secret = "test-only-key";

describe("market account response boundaries", () => {
  let pinia: ReturnType<typeof createPinia>;
  const fetchMock = vi.fn();
  const respond = (payload: unknown, status = 200) =>
    fetchMock.mockResolvedValueOnce(Response.json(payload, { status }));

  beforeEach(() => {
    pinia = createPinia();
    setActivePinia(pinia);
    vi.stubGlobal("fetch", fetchMock);
  });

  afterEach(() => {
    disposePinia(pinia);
    fetchMock.mockReset();
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it("requires admin roles and matches writes to the selected user", async () => {
    const store = usePluginStore();
    respond({ items: [adminUser] });
    await expect(store.loadAdminUsers()).resolves.toEqual([adminUser]);
    respond({ items: [{ ...adminUser, role: undefined }] });
    await expect(store.loadAdminUsers()).rejects.toThrow("用户列表响应异常");
    respond(null);
    await expect(store.loadAdminUsers()).rejects.toThrow("用户列表响应异常");

    respond(adminUser);
    await expect(store.createInternalUser({ username: "demo" })).resolves.toEqual(adminUser);
    respond({ user: adminUser });
    await expect(store.createInternalUser({})).rejects.toThrow("无法确认");
    for (const mutate of [
      () => store.updateAdminUserRole("user-1", "admin"),
      () => store.muteAdminUser("user-1", { muted_until: date }),
      () => store.unmuteAdminUser("user-1"),
    ]) {
      respond(adminUser);
      await expect(mutate()).resolves.toEqual(adminUser);
      respond({ ...adminUser, id: "user-2" });
      await expect(mutate()).rejects.toThrow("无法确认");
    }

    respond({ deleted: true });
    await expect(store.deleteAdminUser("user-1")).resolves.toEqual({ deleted: true });
    const badReceipts = [{ deleted: false }, { deleted: 1 }, { deleted: true, user_id: "user-2" }];
    for (const receipt of badReceipts) {
      respond(receipt);
      await expect(store.deleteAdminUser("user-1")).rejects.toThrow("无法确认");
    }
  });

  it("requires both grant lists and a matching grant on each mutation", async () => {
    const store = usePluginStore();
    respond({ outgoing: [grant], incoming: [] });
    await expect(store.loadMyPluginGrants()).resolves.toEqual({ outgoing: [grant], incoming: [] });
    respond({ outgoing: [grant] });
    await expect(store.loadMyPluginGrants()).rejects.toThrow("协作授权列表响应异常");
    respond({ outgoing: [], incoming: [{ ...grant, plugins: [{ id: "plugin-1" }] }] });
    await expect(store.loadMyPluginGrants()).rejects.toThrow("协作授权列表响应异常");

    const payload = { scope: "selected" as const, plugin_ids: ["plugin-1"] };
    respond(grant);
    const invitation = { ...payload, grantee_username: "helper" };
    await expect(store.createPluginGrant(invitation)).resolves.toEqual(grant);
    for (const mutate of [
      () => store.updatePluginGrant("grant-1", payload),
      () => store.revokePluginGrant("grant-1"),
      () => store.acceptPluginGrant("grant-1"),
      () => store.declinePluginGrant("grant-1"),
      () => store.leavePluginGrant("grant-1"),
    ]) {
      respond({ ...grant, id: "grant-2" });
      await expect(mutate()).rejects.toThrow("无法确认");
    }
    respond({ ...grant, status: "active", accepted_at: date });
    await expect(store.acceptPluginGrant("grant-1")).resolves.toMatchObject({ accepted_at: date });
  });

  it("accepts either delegated repository URL but rejects wrong field types", async () => {
    const store = usePluginStore();
    const delegated = { items: [repository], has_github_app_installations: true };
    respond(delegated);
    await expect(store.loadDelegatedGrantRepositories("grant-1")).resolves.toMatchObject({
      items: [
        {
          ...repository,
          repo: repository.repo_url,
          owner_type: "User",
          auth_source: "github_app",
          installation_id: null,
          fork: false,
          submitted: false,
        },
      ],
    });
    const { repo_url, ...rest } = repository;
    respond({ ...delegated, items: [{ ...rest, repo: repo_url }] });
    await expect(store.loadDelegatedGrantRepositories("grant-1")).resolves.toMatchObject({
      items: [{ repo: repository.repo_url }],
    });
    respond({ ...delegated, items: [{ ...repository, repo: 42 }] });
    await expect(store.loadDelegatedGrantRepositories("grant-1")).rejects.toThrow("响应异常");
  });

  it("shares the paginated Git response contract and keeps platform error codes", async () => {
    const store = usePluginStore();
    const gitlabRepo = {
      ...repository,
      provider: "gitlab",
      repo: "https://gitlab.com/group/astrbot_plugin_demo",
      owner_type: "group",
      description: "",
      fork: false,
      submitted: false,
    };
    const valid = { items: [gitlabRepo], next_page: 2, next_cursor: "future" };
    respond(valid);
    await expect(store.loadProviderRepositories("gitlab")).resolves.toEqual(valid);
    respond({ items: [], next_page: 0 });
    await expect(store.loadGithubRepositories()).rejects.toThrow("仓库列表响应异常");
    respond({ items: [null], next_page: null });
    await expect(store.loadProviderRepositories("gitea")).rejects.toThrow("仓库列表响应异常");

    for (const provider of ["gitlab", "github"] as const) {
      respond({ error: "Authorization required", code: "authorization_required" }, 403);
      await expect(store.loadProviderRepositories(provider)).rejects.toMatchObject({
        message: "Authorization required",
        code: "authorization_required",
      });
    }
    respond(null, 502);
    await expect(store.loadProviderRepositories("atomgit")).rejects.toThrow("仓库列表加载失败");
  });

  it("validates App installation lists and matches sync and unlink receipts", async () => {
    const store = usePluginStore();
    respond({ items: [installation], repositories: [] });
    await expect(store.loadGithubAppInstallations()).resolves.toEqual({
      items: [installation],
      repositories: [],
    });
    respond({ items: [{ ...installation, account_type: "group" }], repositories: [] });
    await expect(store.loadGithubAppInstallations()).rejects.toThrow("授权列表响应异常");
    respond({ items: [], repositories: [{}] });
    await expect(store.loadGithubAppInstallations()).rejects.toThrow("授权列表响应异常");
    respond({ installation: { ...installation, installation_id: "18" } });
    await expect(store.syncGithubAppInstallation("17")).rejects.toThrow("无法确认");
    respond({ installation: { ...installation, installation_id: "18", status: "revoked" } });
    await expect(store.unlinkGithubAppInstallation("17")).rejects.toThrow("无法确认");
  });

  it("keeps secrets out of key lists and diagnostics and accepts repeat deletion", async () => {
    const store = usePluginStore();
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
    const metadata = { ...apiKey, last_used_at: null, future_field: "retained" };
    respond({ items: [{ ...metadata, key: secret }] });
    await expect(store.loadMyApiKeys()).resolves.toEqual([metadata]);
    respond({ items: [{ ...metadata, scopes: false, key: secret }] });
    await expect(store.loadMyApiKeys()).rejects.toThrow("访问密钥列表响应异常");
    expect(warn).toHaveBeenCalledWith(expect.any(String), ["items.0.scopes"]);
    expect(JSON.stringify(warn.mock.calls)).not.toContain(secret);

    respond({ ...apiKey, key: secret });
    await expect(store.createMyApiKey({})).resolves.toEqual({ ...apiKey, key: secret });
    for (const receipt of [{ ...apiKey }, { ...apiKey, id: undefined, key: secret }]) {
      respond(receipt);
      await expect(store.createMyApiKey({})).rejects.toThrow("无法确认");
    }
    respond({ deleted: 0 });
    await expect(store.deleteMyApiKey("key-1")).resolves.toEqual({ deleted: 0 });
    respond({ deleted: 1, api_key_id: "key-1" });
    await expect(store.deleteMyApiKey("key-1")).resolves.toMatchObject({ deleted: 1 });
    for (const receipt of [{ deleted: true }, { deleted: 1, id: "key-1", api_key_id: "key-2" }]) {
      respond(receipt);
      await expect(store.deleteMyApiKey("key-1")).rejects.toThrow("无法确认");
    }
  });
});
