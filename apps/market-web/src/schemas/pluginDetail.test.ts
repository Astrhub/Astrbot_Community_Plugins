import { afterEach, describe, expect, it, vi } from "vite-plus/test";
import { requireAuthorPage } from "./community";
import { requirePluginDetail, requirePluginReceipt } from "./pluginDetail";

const detail = {
  id: 17,
  name: "astrbot_plugin_test",
  status: "listed",
  likes: 1,
  liked: false,
  can_manage: false,
  management_role: "none",
  comments: [],
};

const author = {
  username: "alice",
  display_name: "Alice",
  bio: "",
  avatar_url: "",
  github_url: "",
  oauth_profiles: [],
};

describe("market response schemas", () => {
  afterEach(() => {
    vi.unstubAllEnvs();
    vi.restoreAllMocks();
  });

  it("preserves extra fields and nested replies and normalizes nullable comment display fields", () => {
    const parsed = requirePluginDetail(
      {
        ...detail,
        future_field: { available: true },
        comments: [
          {
            id: "c1",
            plugin_id: 17,
            user_id: "u1",
            parent_id: null,
            body: "评论",
            likes: 0,
            muted: false,
            deleted: false,
            created_at: "2026-12-01T00:00:00Z",
            public_username: null,
            github_login: null,
            github_name: null,
            role: null,
            liked: false,
            is_admin: false,
            can_delete: false,
            is_plugin_author: false,
            floor: 1,
            replies: [{ id: "c2", body: "回复", replies: [{ id: "c3", body: "再回复" }] }],
          },
        ],
      },
      "17",
    );
    expect(parsed).toHaveProperty("future_field", { available: true });
    expect(parsed.comments[0]?.public_username).toBeUndefined();
    expect(parsed.comments[0]?.role).toBeUndefined();
    expect(parsed.comments[0]?.replies?.[0]?.replies?.[0]?.id).toBe("c3");
  });

  it("logs only the invalid field path in development", () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => undefined);
    vi.stubEnv("DEV", true);
    expect(() =>
      requirePluginReceipt({ ...detail, status: "private-value" }, 17, "回执异常"),
    ).toThrow("回执异常");
    expect(warn.mock.calls).toEqual([[expect.stringContaining("回执异常"), ["status"]]]);

    vi.stubEnv("DEV", false);
    expect(() =>
      requirePluginReceipt({ name: detail.name, status: "listed" }, 17, "回执异常"),
    ).toThrow("回执异常");
    expect(warn).toHaveBeenCalledTimes(1);
  });

  it("normalizes partially valid author items but rejects all-malformed nonempty lists", () => {
    expect(
      requireAuthorPage({ ...author, items: [null, { id: 17, name: detail.name }] }).items,
    ).toMatchObject([{ id: 17, list_index: 0 }]);
    expect(() => requireAuthorPage({ ...author, items: [null, {}] })).toThrow("作者资料异常");
  });
});
