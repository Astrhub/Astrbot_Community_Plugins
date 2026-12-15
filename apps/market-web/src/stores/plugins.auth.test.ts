// @vitest-environment jsdom
import { createPinia, setActivePinia } from "pinia";
import { beforeEach, afterEach, describe, expect, it, vi } from "vite-plus/test";
import { USER_PREVIEW_CACHE_KEY, writeCachedUserPreview } from "@/utils/bootstrapCache";
import type { User } from "@/types";
import { usePluginStore } from "./plugins";

const userA = {
  id: "u-alice",
  username: "alice",
  public_username: "alice",
  role: "user",
  account_tier: "user",
  is_developer: true,
  has_oauth_binding: true,
  has_github_app_installation: false,
  can_submit_plugin: true,
  has_delegated_plugins: false,
  has_active_plugins: true,
  has_password: true,
  bio: "A 的简介",
  avatar_url: "https://cdn.example/a.png",
  effective_avatar_url: "https://cdn.example/a.png",
  avatar_backend: "oauth",
  email: "alice@example.com",
  email_verified: true,
  created_at: "2026-01-01T00:00:00Z",
};

const userB = {
  ...userA,
  id: "u-bob",
  username: "bob",
  public_username: "bob",
  bio: "B 的简介",
  avatar_url: "https://cdn.example/b.png",
  effective_avatar_url: "https://cdn.example/b.png",
  email: "bob@example.com",
};

const sessionInfo = {
  id: "sess-1",
  trusted: false,
  device_label: "Chrome",
  ip_address: "127.0.0.1",
  created_at: "2026-01-01T00:00:00Z",
  last_seen_at: "2026-01-02T00:00:00Z",
  expires_at: "2027-01-01T00:00:00Z",
  is_current: true,
};

function deferred<T>() {
  let resolve!: (value: T | PromiseLike<T>) => void;
  let reject!: (reason?: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

function jsonResponse(body: unknown, status = 200) {
  return {
    ok: status < 400,
    status,
    json: async () => body,
  };
}

function noContentResponse() {
  return {
    ok: true,
    status: 204,
    json: async () => {
      throw new Error("no body");
    },
  };
}

function installFetchRouter(handler: (pathname: string, init?: RequestInit) => unknown): void {
  vi.stubGlobal(
    "fetch",
    vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
      const url = input instanceof Request ? input.url : input.toString();
      return handler(new URL(url, "http://localhost").pathname, init);
    }),
  );
}

function loginReceipt(init?: RequestInit) {
  const body = init?.body;
  const payload = JSON.parse(typeof body === "string" ? body : "{}") as { username?: string };
  return jsonResponse({
    user: payload.username === "bob" ? userB : userA,
    session: sessionInfo,
  });
}

async function flushMicrotasks(): Promise<void> {
  await Promise.resolve();
  await Promise.resolve();
  await Promise.resolve();
}

beforeEach(() => {
  localStorage.clear();
  vi.unstubAllGlobals();
  setActivePinia(createPinia());
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("identity and session responses", () => {
  it("late GET /v1/me 200 for a previous account must not restore it after switching accounts", async () => {
    const meResponse = deferred<ReturnType<typeof jsonResponse>>();
    installFetchRouter((pathname, init) => {
      const method = init?.method || "GET";
      if (pathname === "/v1/auth/internal/login" && method === "POST") return loginReceipt(init);
      if (pathname === "/v1/auth/logout" && method === "POST") return noContentResponse();
      if (pathname === "/v1/me/notifications/unread-count" && method === "GET") {
        return jsonResponse({ count: 0 });
      }
      if (pathname === "/v1/me" && method === "GET") return meResponse.promise;
      throw new Error(`unexpected request ${method} ${pathname}`);
    });
    const store = usePluginStore();

    await store.loginWithPassword({ username: "alice", password: "Passw0rd!x" });
    const pending = store.loadCurrentUser({ force: true });
    await store.logout();
    await store.loginWithPassword({ username: "bob", password: "Passw0rd!x" });
    meResponse.resolve(jsonResponse(userA));
    await pending;

    expect(store.currentUser?.id).toBe("u-bob");
    const cached = JSON.parse(localStorage.getItem(USER_PREVIEW_CACHE_KEY)!);
    expect(cached.value.username).toBe("bob");
  });

  it("late GET /v1/me 401 for a previous session must not clear the current account", async () => {
    const meResponse = deferred<ReturnType<typeof jsonResponse>>();
    installFetchRouter((pathname, init) => {
      const method = init?.method || "GET";
      if (pathname === "/v1/auth/internal/login" && method === "POST") return loginReceipt(init);
      if (pathname === "/v1/auth/logout" && method === "POST") return noContentResponse();
      if (pathname === "/v1/me/notifications/unread-count" && method === "GET") {
        return jsonResponse({ count: 0 });
      }
      if (pathname === "/v1/me" && method === "GET") return meResponse.promise;
      throw new Error(`unexpected request ${method} ${pathname}`);
    });
    const store = usePluginStore();

    await store.loginWithPassword({ username: "alice", password: "Passw0rd!x" });
    const pending = store.loadCurrentUser({ force: true });
    await store.logout();
    await store.loginWithPassword({ username: "bob", password: "Passw0rd!x" });
    meResponse.resolve(jsonResponse({}, 401));
    await pending;

    expect(store.currentUser?.id).toBe("u-bob");
    const cached = JSON.parse(localStorage.getItem(USER_PREVIEW_CACHE_KEY)!);
    expect(cached.value.username).toBe("bob");
  });

  it("late profile update receipt must not overwrite the current account", async () => {
    const profileResponse = deferred<ReturnType<typeof jsonResponse>>();
    installFetchRouter((pathname, init) => {
      const method = init?.method || "GET";
      if (pathname === "/v1/auth/internal/login" && method === "POST") return loginReceipt(init);
      if (pathname === "/v1/auth/logout" && method === "POST") return noContentResponse();
      if (pathname === "/v1/me/notifications/unread-count" && method === "GET") {
        return jsonResponse({ count: 0 });
      }
      if (pathname === "/v1/me/profile" && method === "PATCH") return profileResponse.promise;
      throw new Error(`unexpected request ${method} ${pathname}`);
    });
    const store = usePluginStore();

    await store.loginWithPassword({ username: "alice", password: "Passw0rd!x" });
    const pending = store.updateProfile({ bio: "A 改过的简介" });
    await store.logout();
    await store.loginWithPassword({ username: "bob", password: "Passw0rd!x" });
    profileResponse.resolve(jsonResponse({ ...userA, bio: "A 改过的简介" }));
    await pending;

    expect(store.currentUser?.id).toBe("u-bob");
    expect(store.currentUser?.bio).toBe("B 的简介");
    const cached = JSON.parse(localStorage.getItem(USER_PREVIEW_CACHE_KEY)!);
    expect(cached.value.username).toBe("bob");
  });

  it("late avatar upload receipt must not overwrite the current account", async () => {
    const avatarResponse = deferred<ReturnType<typeof jsonResponse>>();
    installFetchRouter((pathname, init) => {
      const method = init?.method || "GET";
      if (pathname === "/v1/auth/internal/login" && method === "POST") return loginReceipt(init);
      if (pathname === "/v1/auth/logout" && method === "POST") return noContentResponse();
      if (pathname === "/v1/me/notifications/unread-count" && method === "GET") {
        return jsonResponse({ count: 0 });
      }
      if (pathname === "/v1/me/avatar" && method === "POST") return avatarResponse.promise;
      throw new Error(`unexpected request ${method} ${pathname}`);
    });
    const store = usePluginStore();

    await store.loginWithPassword({ username: "alice", password: "Passw0rd!x" });
    const pending = store.uploadMyAvatar(new File(["x"], "a.png", { type: "image/png" }));
    await store.logout();
    await store.loginWithPassword({ username: "bob", password: "Passw0rd!x" });
    avatarResponse.resolve(jsonResponse({ user: { ...userA, avatar_backend: "uploaded" } }));
    await pending;

    expect(store.currentUser?.id).toBe("u-bob");
    expect(store.currentUser?.bio).toBe("B 的简介");
    const cached = JSON.parse(localStorage.getItem(USER_PREVIEW_CACHE_KEY)!);
    expect(cached.value.username).toBe("bob");
  });

  it("late current-session revoke receipt must not clear the current account", async () => {
    const revokeResponse = deferred<ReturnType<typeof jsonResponse>>();
    installFetchRouter((pathname, init) => {
      const method = init?.method || "GET";
      if (pathname === "/v1/auth/internal/login" && method === "POST") return loginReceipt(init);
      if (pathname === "/v1/auth/logout" && method === "POST") return noContentResponse();
      if (pathname === "/v1/me/notifications/unread-count" && method === "GET") {
        return jsonResponse({ count: 0 });
      }
      if (pathname === "/v1/me/sessions/sess-old" && method === "DELETE") {
        return revokeResponse.promise;
      }
      throw new Error(`unexpected request ${method} ${pathname}`);
    });
    const store = usePluginStore();

    await store.loginWithPassword({ username: "alice", password: "Passw0rd!x" });
    const pending = store.revokeMySession("sess-old");
    await store.logout();
    await store.loginWithPassword({ username: "bob", password: "Passw0rd!x" });
    revokeResponse.resolve(jsonResponse({ revoked: true, is_current: true }));
    await pending;

    expect(store.currentUser?.id).toBe("u-bob");
    const cached = JSON.parse(localStorage.getItem(USER_PREVIEW_CACHE_KEY)!);
    expect(cached.value.username).toBe("bob");
  });

  it("late logout completion must not clear the account signed in afterwards", async () => {
    const logoutResponse = deferred<ReturnType<typeof noContentResponse>>();
    installFetchRouter((pathname, init) => {
      const method = init?.method || "GET";
      if (pathname === "/v1/auth/internal/login" && method === "POST") return loginReceipt(init);
      if (pathname === "/v1/me/notifications/unread-count" && method === "GET") {
        return jsonResponse({ count: 0 });
      }
      if (pathname === "/v1/auth/logout" && method === "POST") return logoutResponse.promise;
      throw new Error(`unexpected request ${method} ${pathname}`);
    });
    const store = usePluginStore();

    await store.loginWithPassword({ username: "alice", password: "Passw0rd!x" });
    const pending = store.logout();
    await store.loginWithPassword({ username: "bob", password: "Passw0rd!x" });
    logoutResponse.resolve(noContentResponse());
    await pending;

    expect(store.currentUser?.id).toBe("u-bob");
    const cached = JSON.parse(localStorage.getItem(USER_PREVIEW_CACHE_KEY)!);
    expect(cached.value.username).toBe("bob");
  });

  it("late unread count for a previous account must not be shown", async () => {
    const lateUnread = deferred<ReturnType<typeof jsonResponse>>();
    let unreadRequests = 0;
    installFetchRouter((pathname, init) => {
      const method = init?.method || "GET";
      if (pathname === "/v1/auth/internal/login" && method === "POST") return loginReceipt(init);
      if (pathname === "/v1/auth/logout" && method === "POST") return noContentResponse();
      if (pathname === "/v1/me/notifications/unread-count" && method === "GET") {
        unreadRequests += 1;
        if (unreadRequests === 1) return jsonResponse({ count: 0 });
        if (unreadRequests === 2) return lateUnread.promise;
        return jsonResponse({ count: 1 });
      }
      throw new Error(`unexpected request ${method} ${pathname}`);
    });
    const store = usePluginStore();

    await store.loginWithPassword({ username: "alice", password: "Passw0rd!x" });
    await flushMicrotasks();
    const pending = store.loadUnreadNotificationCount();
    await store.logout();
    await store.loginWithPassword({ username: "bob", password: "Passw0rd!x" });
    await flushMicrotasks();
    lateUnread.resolve(jsonResponse({ count: 7 }));
    await pending;

    expect(store.unreadNotificationCount).toBe(1);
  });

  it("login receipt without a user must reject and leave the store signed out", async () => {
    installFetchRouter((pathname, init) => {
      const method = init?.method || "GET";
      if (pathname === "/v1/auth/internal/login" && method === "POST") return jsonResponse({});
      throw new Error(`unexpected request ${method} ${pathname}`);
    });
    const store = usePluginStore();

    await expect(
      store.loginWithPassword({ username: "alice", password: "Passw0rd!x" }),
    ).rejects.toThrow();
    expect(store.currentUser).toBeNull();
    expect(localStorage.getItem(USER_PREVIEW_CACHE_KEY)).toBeNull();
  });

  it("login receipt with a user lacking an id must reject and leave the store signed out", async () => {
    installFetchRouter((pathname, init) => {
      const method = init?.method || "GET";
      if (pathname === "/v1/auth/internal/login" && method === "POST") {
        return jsonResponse({ user: {} });
      }
      throw new Error(`unexpected request ${method} ${pathname}`);
    });
    const store = usePluginStore();

    await expect(
      store.loginWithPassword({ username: "alice", password: "Passw0rd!x" }),
    ).rejects.toThrow();
    expect(store.currentUser).toBeNull();
    expect(localStorage.getItem(USER_PREVIEW_CACHE_KEY)).toBeNull();
  });

  it("login receipt that is not JSON must reject and leave the store signed out", async () => {
    installFetchRouter((pathname, init) => {
      const method = init?.method || "GET";
      if (pathname === "/v1/auth/internal/login" && method === "POST") {
        return {
          ok: true,
          status: 200,
          json: async () => {
            throw new SyntaxError("Unexpected token <");
          },
        };
      }
      throw new Error(`unexpected request ${method} ${pathname}`);
    });
    const store = usePluginStore();

    await expect(
      store.loginWithPassword({ username: "alice", password: "Passw0rd!x" }),
    ).rejects.toThrow();
    expect(store.currentUser).toBeNull();
    expect(localStorage.getItem(USER_PREVIEW_CACHE_KEY)).toBeNull();
  });

  it("email registration receipt without a user must reject and leave the store signed out", async () => {
    installFetchRouter((pathname, init) => {
      const method = init?.method || "GET";
      if (pathname === "/v1/auth/email/register" && method === "POST") return jsonResponse({});
      throw new Error(`unexpected request ${method} ${pathname}`);
    });
    const store = usePluginStore();

    await expect(
      store.registerWithEmailDirect({
        username: "alice",
        email: "alice@example.com",
        password: "Passw0rd!x",
        trust_device: false,
      }),
    ).rejects.toThrow();
    expect(store.currentUser).toBeNull();
    expect(localStorage.getItem(USER_PREVIEW_CACHE_KEY)).toBeNull();
  });

  it("session revoke with a non-boolean is_current must reject and keep the account", async () => {
    installFetchRouter((pathname, init) => {
      const method = init?.method || "GET";
      if (pathname === "/v1/auth/internal/login" && method === "POST") return loginReceipt(init);
      if (pathname === "/v1/me/notifications/unread-count" && method === "GET") {
        return jsonResponse({ count: 0 });
      }
      if (pathname === "/v1/me/sessions/sess-1" && method === "DELETE") {
        return jsonResponse({ revoked: true, is_current: "false" });
      }
      throw new Error(`unexpected request ${method} ${pathname}`);
    });
    const store = usePluginStore();

    await store.loginWithPassword({ username: "alice", password: "Passw0rd!x" });
    await expect(store.revokeMySession("sess-1")).rejects.toThrow();
    expect(store.currentUser?.id).toBe("u-alice");
    const cached = JSON.parse(localStorage.getItem(USER_PREVIEW_CACHE_KEY)!);
    expect(cached.value.username).toBe("alice");
  });

  it("password reset verify receipt uses the real { reset: true } shape", async () => {
    installFetchRouter((pathname, init) => {
      const method = init?.method || "GET";
      if (pathname === "/v1/auth/email/password-reset/verify" && method === "POST") {
        return jsonResponse({ reset: true });
      }
      throw new Error(`unexpected request ${method} ${pathname}`);
    });
    const store = usePluginStore();
    const payload = { reset_id: "r1", code: "123456", new_password: "Passw0rd!x" };

    await expect(store.verifyPasswordResetCode(payload)).resolves.toEqual({ reset: true });

    installFetchRouter((pathname, init) => {
      const method = init?.method || "GET";
      if (pathname === "/v1/auth/email/password-reset/verify" && method === "POST") {
        return jsonResponse({ ok: true });
      }
      throw new Error(`unexpected request ${method} ${pathname}`);
    });
    await expect(store.verifyPasswordResetCode(payload)).rejects.toThrow();
  });

  it("session list with a malformed item must reject", async () => {
    installFetchRouter((pathname, init) => {
      const method = init?.method || "GET";
      if (pathname === "/v1/me/sessions" && method === "GET") {
        return jsonResponse({ items: [{ id: "sess-1", is_current: "yes" }] });
      }
      throw new Error(`unexpected request ${method} ${pathname}`);
    });
    const store = usePluginStore();

    await expect(store.loadMySessions()).rejects.toThrow();
  });

  it("session list returns the server session unchanged", async () => {
    installFetchRouter((pathname, init) => {
      const method = init?.method || "GET";
      if (pathname === "/v1/me/sessions" && method === "GET") {
        return jsonResponse({ items: [sessionInfo] });
      }
      throw new Error(`unexpected request ${method} ${pathname}`);
    });
    const store = usePluginStore();

    await expect(store.loadMySessions()).resolves.toEqual([sessionInfo]);
  });

  it("oauth identity list with a malformed item must reject", async () => {
    const validIdentity = {
      id: "oi-1",
      provider: "github",
      instance_url: "",
      provider_user_id: "1",
      provider_login: "alice",
    };
    let calls = 0;
    installFetchRouter((pathname, init) => {
      const method = init?.method || "GET";
      if (pathname === "/v1/me/oauth-identities" && method === "GET") {
        calls += 1;
        if (calls === 1) {
          return jsonResponse({ items: [{ id: 1, provider: "github" }] });
        }
        return jsonResponse({
          items: [validIdentity],
          has_password: true,
          can_unbind_any: true,
        });
      }
      throw new Error(`unexpected request ${method} ${pathname}`);
    });
    const store = usePluginStore();

    await expect(store.loadMyOAuthIdentities()).rejects.toThrow();
    await expect(store.loadMyOAuthIdentities()).resolves.toEqual([validIdentity]);
  });
});

describe("cross-tab preview sync", () => {
  function installCrossTabRouter(onMe: () => unknown): void {
    installFetchRouter((pathname, init) => {
      const method = init?.method || "GET";
      if (pathname === "/v1/auth/internal/login" && method === "POST") return loginReceipt(init);
      if (pathname === "/v1/auth/logout" && method === "POST") return noContentResponse();
      if (pathname === "/v1/me/notifications/unread-count" && method === "GET") {
        return jsonResponse({ count: 0 });
      }
      if (pathname === "/v1/me" && method === "GET") return onMe();
      throw new Error(`unexpected request ${method} ${pathname}`);
    });
  }

  function dispatchPreviewStorageEvent(newValue: string | null): void {
    window.dispatchEvent(
      new StorageEvent("storage", {
        key: USER_PREVIEW_CACHE_KEY,
        newValue,
        storageArea: localStorage,
      }),
    );
  }

  it("preview removal from another tab signs this tab out", async () => {
    installCrossTabRouter(() => jsonResponse({}, 401));
    const store = usePluginStore();

    await store.loginWithPassword({ username: "alice", password: "Passw0rd!x" });
    localStorage.removeItem(USER_PREVIEW_CACHE_KEY);
    dispatchPreviewStorageEvent(null);

    await vi.waitFor(() => expect(store.currentUser).toBeNull());
    expect(store.currentUserPreview).toBeNull();
  });

  it("preview written by another tab switches this tab to that account", async () => {
    installCrossTabRouter(() => jsonResponse(userB));
    const store = usePluginStore();

    await store.loginWithPassword({ username: "alice", password: "Passw0rd!x" });
    writeCachedUserPreview(userB as User);
    const newValue = localStorage.getItem(USER_PREVIEW_CACHE_KEY);
    dispatchPreviewStorageEvent(newValue);

    await vi.waitFor(() => expect(store.currentUser?.id).toBe("u-bob"));
    expect(store.currentUserPreview?.username).toBe("bob");
  });

  it("storage events for other keys do not reload the current user", async () => {
    let meRequests = 0;
    installCrossTabRouter(() => {
      meRequests += 1;
      return jsonResponse(userA);
    });
    const store = usePluginStore();

    await store.loginWithPassword({ username: "alice", password: "Passw0rd!x" });
    window.dispatchEvent(
      new StorageEvent("storage", {
        key: "theme-mode",
        newValue: "dark",
        storageArea: localStorage,
      }),
    );
    await new Promise((resolve) => setTimeout(resolve, 0));

    expect(meRequests).toBe(0);
    expect(store.currentUser?.id).toBe("u-alice");
  });

  it("late response from before another tab switched accounts is ignored", async () => {
    const lateMeResponse = deferred<ReturnType<typeof jsonResponse>>();
    let meRequests = 0;
    installCrossTabRouter(() => {
      meRequests += 1;
      return meRequests === 1 ? lateMeResponse.promise : jsonResponse(userB);
    });
    const store = usePluginStore();

    await store.loginWithPassword({ username: "alice", password: "Passw0rd!x" });
    const pending = store.loadCurrentUser({ force: true });
    writeCachedUserPreview(userB as User);
    const newValue = localStorage.getItem(USER_PREVIEW_CACHE_KEY);
    dispatchPreviewStorageEvent(newValue);

    await vi.waitFor(() => expect(store.currentUser?.id).toBe("u-bob"));
    lateMeResponse.resolve(jsonResponse(userA));
    await pending;

    expect(store.currentUser?.id).toBe("u-bob");
    expect(store.currentUserPreview?.username).toBe("bob");
  });
});
