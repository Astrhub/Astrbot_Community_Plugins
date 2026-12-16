// @vitest-environment jsdom

import { createPinia, setActivePinia } from "pinia";
import { afterEach, beforeEach, describe, expect, it, vi } from "vite-plus/test";
import { useAuthStore } from "./auth";
import { usePluginStore } from "./plugins";

const plugin = {
  id: 17,
  name: "astrbot_plugin_test",
  display_name: "原始插件",
  status: "listed",
  likes: 1,
  cdn_enabled: true,
  download_url: "/packages/17/artifact",
};

const notification = {
  id: "n1",
  user_id: "u1",
  type: "system",
  title: "通知",
  body: "正文",
  metadata: {},
  read: false,
  created_at: "2026-12-01T00:00:00Z",
};
const notificationPage = { items: [notification], total: 1, unread_count: 1, limit: 20, offset: 0 };

function mockResponses(...responses: Response[]) {
  const fetchMock = vi.fn();
  for (const response of responses) fetchMock.mockResolvedValueOnce(response);
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

describe("market community responses", () => {
  beforeEach(() => {
    setActivePinia(createPinia());
  });
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it("rejects corrupted detail, like, metadata and comment receipts without changing the list", async () => {
    const detail = {
      ...plugin,
      liked: true,
      can_manage: false,
      management_role: "none",
      comments: [],
    };
    mockResponses(
      Response.json({ items: [plugin] }),
      Response.json({ ...detail, comments: {} }),
      Response.json({ ...detail, likes: "2" }),
      Response.json({ ...plugin, status: "unknown" }),
      Response.json({ ...plugin, id: 18 }),
      Response.json({ id: "c1", body: 42 }, { status: 201 }),
    );
    const store = usePluginStore();
    await store.loadPlugins();
    const original = [...store.plugins];
    await expect(store.loadPluginDetail(17)).rejects.toThrow("插件详情异常");
    await expect(store.likePlugin(17)).rejects.toThrow("插件详情异常");
    await expect(store.updatePluginMetadata(17, {})).rejects.toThrow("插件信息异常");
    await expect(store.updatePluginMetadata(17, {})).rejects.toThrow("插件信息异常");
    await expect(store.addPluginComment(17, { body: "评论" })).rejects.toThrow("评论结果异常");
    expect(store.plugins).toEqual(original);
  });

  it("updates matching numeric and string IDs, clears CDN URLs, and parses the admin 202 receipt", async () => {
    mockResponses(
      Response.json([plugin]),
      Response.json({ ...plugin, cdn_enabled: undefined }),
      Response.json({ ...plugin, id: "17", cdn_enabled: false }),
      Response.json({ accepted: true, plugin_id: "17" }, { status: 202 }),
    );
    const store = usePluginStore();
    await store.loadPlugins();
    await expect(store.updatePluginCdn(17, false)).rejects.toThrow("未返回该插件的 CDN 设置");
    expect(store.plugins[0]).toMatchObject({
      cdn_enabled: true,
      download_url: plugin.download_url,
    });
    await expect(store.updatePluginCdn(17, false)).resolves.toMatchObject({ download_url: "" });
    expect(store.plugins[0]).toMatchObject({ cdn_enabled: false, download_url: "" });
    await expect(store.refreshAdminPluginGithubMetadata(17)).resolves.toEqual({
      accepted: true,
      plugin_id: "17",
    });
  });

  it("keeps the previous unread count on corrupted list and count data, even after deletion", async () => {
    const error = vi.spyOn(console, "error").mockImplementation(() => undefined);
    mockResponses(
      Response.json(notificationPage),
      Response.json({ ...notificationPage, items: [{ ...notification, read: "false" }] }),
      Response.json({ count: "bad" }),
      Response.json({ deleted: 1 }),
      Response.json({ count: -1 }),
      Response.json({ deleted: "1" }),
    );
    const store = usePluginStore();
    await store.loadNotifications();
    await expect(store.loadNotifications()).rejects.toThrow("消息列表响应异常");
    await expect(store.loadUnreadNotificationCount()).rejects.toThrow("未读消息数响应异常");
    await expect(store.deleteNotification("n1")).resolves.toBe(1);
    expect(error).toHaveBeenCalledWith("删除消息后刷新未读数失败");
    await expect(store.clearNotifications()).rejects.toThrow("清空消息回执异常");
    expect(store.unreadNotificationCount).toBe(1);
  });

  it("does not apply late list and clear responses after switching accounts", async () => {
    const error = vi.spyOn(console, "error").mockImplementation(() => undefined);
    const list = Promise.withResolvers<Response>();
    const clear = Promise.withResolvers<Response>();
    const fetchMock = mockResponses(
      Response.json({ id: "u1", role: "user" }),
      Response.json({ count: 1 }),
    );
    fetchMock
      .mockReturnValueOnce(list.promise)
      .mockReturnValueOnce(clear.promise)
      .mockResolvedValueOnce(Response.json({ id: "u2", role: "user" }))
      .mockResolvedValueOnce(Response.json({ count: "bad" }))
      .mockResolvedValueOnce(Response.json({ count: 4 }));
    const authStore = useAuthStore();
    const store = usePluginStore();
    await authStore.loadCurrentUser();
    await vi.waitFor(() => expect(store.unreadNotificationCount).toBe(1));
    const pendingList = store.loadNotifications();
    const pendingClear = store.clearNotifications();
    await authStore.loadCurrentUser({ force: true });
    expect(authStore.currentUser?.id).toBe("u2");
    await vi.waitFor(() => expect(error).toHaveBeenCalledWith("确认身份后刷新未读数失败"));
    expect(store.unreadNotificationCount).toBe(0);
    await store.loadUnreadNotificationCount();
    const staleList = expect(pendingList).rejects.toThrow("登录状态已变化");
    list.resolve(Response.json(notificationPage));
    clear.resolve(Response.json({ deleted: 1 }));
    await Promise.all([staleList, pendingClear]);
    expect(store.unreadNotificationCount).toBe(4);
  });
});
