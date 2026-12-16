// @vitest-environment jsdom
import { createPinia, disposePinia, setActivePinia } from "pinia";
import { beforeEach, afterEach, describe, expect, it, vi } from "vite-plus/test";
import { USER_PREVIEW_CACHE_KEY, writeUserPreviewEntry } from "@/utils/bootstrapCache";
import type { User } from "@/types";
import { useAuthStore } from "@/stores/auth";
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

interface QueuedLockController {
  releaseNext: () => Promise<void>;
  pendingCount: () => number;
}

function stubQueuedLock(queuedLockName: string): QueuedLockController {
  const queue: Array<() => void> = [];
  vi.stubGlobal("navigator", {
    locks: {
      request: vi.fn((name: string, optionsOrTask: unknown, maybeTask?: unknown) => {
        const callback = (typeof optionsOrTask === "function" ? optionsOrTask : maybeTask) as (
          lock: object,
        ) => unknown;
        if (name !== queuedLockName) return Promise.resolve(callback({}));
        return new Promise<unknown>((resolve, reject) => {
          queue.push(() => {
            Promise.resolve()
              .then(() => callback({}))
              .then(resolve, reject);
          });
        });
      }),
    },
  });
  return {
    async releaseNext() {
      const next = queue.shift();
      if (!next) return;
      next();
      await flushMicrotasks();
    },
    pendingCount: () => queue.length,
  };
}

function installQueuedSessionLock(): QueuedLockController {
  return stubQueuedLock("astrhub_auth_session");
}

function installQueuedPreviewLock(): QueuedLockController {
  return stubQueuedLock(USER_PREVIEW_CACHE_KEY);
}

interface FakeLockHandle {
  name: string;
}

interface FakeLockOptions {
  ifAvailable?: boolean;
}

type FakeLockCallback<T> = (lock: FakeLockHandle | null) => T | Promise<T>;

class FakeLockManager {
  private readonly busy = new Set<string>();
  private readonly queues = new Map<string, Array<() => void>>();

  request<T>(
    name: string,
    optionsOrCallback: FakeLockOptions | FakeLockCallback<T>,
    maybeCallback?: FakeLockCallback<T>,
  ): Promise<T | null> {
    const options: FakeLockOptions =
      typeof optionsOrCallback === "function" ? {} : optionsOrCallback;
    const callback = typeof optionsOrCallback === "function" ? optionsOrCallback : maybeCallback;
    if (!callback) throw new Error(`missing lock callback for ${name}`);

    if (this.busy.has(name)) {
      if (options.ifAvailable) return Promise.resolve(callback(null));
      return new Promise<T | null>((resolve, reject) => {
        const queue = this.queues.get(name) ?? [];
        queue.push(() => {
          this.run(name, callback).then(resolve, reject);
        });
        this.queues.set(name, queue);
      });
    }
    return this.run(name, callback);
  }

  private run<T>(name: string, callback: FakeLockCallback<T>): Promise<T | null> {
    this.busy.add(name);
    let result: T | Promise<T>;
    try {
      result = callback({ name });
    } catch (error) {
      this.release(name);
      return Promise.reject(error);
    }
    if (result && typeof (result as PromiseLike<T>).then === "function") {
      return Promise.resolve(result).then(
        (value) => {
          this.release(name);
          return value;
        },
        (error) => {
          this.release(name);
          throw error;
        },
      );
    }
    this.release(name);
    return Promise.resolve(result);
  }

  private release(name: string): void {
    this.busy.delete(name);
    const queue = this.queues.get(name);
    const next = queue?.shift();
    if (queue && queue.length === 0) this.queues.delete(name);
    if (next) next();
  }
}

const REPRO_TIMEOUT_MS = 2000;

async function withTimeout<T>(operation: Promise<T>, label: string): Promise<T> {
  let timer: ReturnType<typeof setTimeout> | undefined;
  try {
    return await Promise.race([
      operation,
      new Promise<never>((_, reject) => {
        timer = setTimeout(
          () => reject(new Error(`${label} did not settle within 2 seconds`)),
          REPRO_TIMEOUT_MS,
        );
      }),
    ]);
  } finally {
    if (timer) clearTimeout(timer);
  }
}

let activePinia: ReturnType<typeof createPinia> | null = null;

class FakeBroadcastChannel {
  static instances: FakeBroadcastChannel[] = [];
  readonly name: string;
  onmessage: ((event: MessageEvent) => void) | null = null;
  messages: unknown[] = [];
  closed = false;

  constructor(name: string) {
    this.name = name;
    FakeBroadcastChannel.instances.push(this);
  }

  postMessage(message: unknown): void {
    this.messages.push(message);
  }

  close(): void {
    this.closed = true;
  }

  receive(message: unknown): void {
    this.onmessage?.({ data: message } as MessageEvent);
  }

  static install(): void {
    FakeBroadcastChannel.instances = [];
    vi.stubGlobal("BroadcastChannel", FakeBroadcastChannel);
  }
}

interface AuthRouterOptions {
  login?: (init?: RequestInit) => unknown;
  logout?: (init?: RequestInit) => unknown;
  me?: () => unknown;
  unread?: () => unknown;
  extra?: (pathname: string, init?: RequestInit) => unknown;
}

function installAuthRouter(options: AuthRouterOptions = {}): void {
  installFetchRouter((pathname, init) => {
    const method = init?.method || "GET";
    if (pathname === "/v1/auth/internal/login" && method === "POST") {
      return options.login ? options.login(init) : loginReceipt(init);
    }
    if (pathname === "/v1/auth/logout" && method === "POST") {
      return options.logout ? options.logout(init) : noContentResponse();
    }
    if (pathname === "/v1/me/notifications/unread-count" && method === "GET") {
      return options.unread ? options.unread() : jsonResponse({ count: 0 });
    }
    if (pathname === "/v1/me" && method === "GET" && options.me) {
      return options.me();
    }
    if (options.extra) {
      const result = options.extra(pathname, init);
      if (result !== undefined) return result;
    }
    throw new Error(`unexpected request ${method} ${pathname}`);
  });
}

beforeEach(() => {
  localStorage.clear();
  vi.unstubAllGlobals();
  activePinia = createPinia();
  setActivePinia(activePinia);
});

afterEach(() => {
  if (activePinia) disposePinia(activePinia);
  activePinia = null;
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
    const store = useAuthStore();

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
    const store = useAuthStore();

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
    const store = useAuthStore();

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
    const store = useAuthStore();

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
      if (pathname === "/v1/me" && method === "GET") return jsonResponse(userB);
      if (pathname === "/v1/me/sessions/sess-old" && method === "DELETE") {
        return revokeResponse.promise;
      }
      throw new Error(`unexpected request ${method} ${pathname}`);
    });
    const store = useAuthStore();

    await store.loginWithPassword({ username: "alice", password: "Passw0rd!x" });
    const pending = store.revokeMySession("sess-old");
    await store.logout();
    await store.loginWithPassword({ username: "bob", password: "Passw0rd!x" });
    revokeResponse.resolve(jsonResponse({ revoked: true, is_current: true }));
    await expect(pending).resolves.toBeNull();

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
      if (pathname === "/v1/me" && method === "GET") return jsonResponse(userB);
      if (pathname === "/v1/auth/logout" && method === "POST") return logoutResponse.promise;
      throw new Error(`unexpected request ${method} ${pathname}`);
    });
    const store = useAuthStore();

    await store.loginWithPassword({ username: "alice", password: "Passw0rd!x" });
    const pending = store.logout();
    await store.loginWithPassword({ username: "bob", password: "Passw0rd!x" });
    logoutResponse.resolve(noContentResponse());
    await expect(pending).resolves.toBe(false);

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
    const store = useAuthStore();
    const pluginStore = usePluginStore();

    await store.loginWithPassword({ username: "alice", password: "Passw0rd!x" });
    await flushMicrotasks();
    const pending = pluginStore.loadUnreadNotificationCount();
    await store.logout();
    await store.loginWithPassword({ username: "bob", password: "Passw0rd!x" });
    await flushMicrotasks();
    lateUnread.resolve(jsonResponse({ count: 7 }));
    await pending;

    expect(pluginStore.unreadNotificationCount).toBe(1);
  });

  it("login receipt without a user must reject and leave the store signed out", async () => {
    installFetchRouter((pathname, init) => {
      const method = init?.method || "GET";
      if (pathname === "/v1/auth/internal/login" && method === "POST") return jsonResponse({});
      throw new Error(`unexpected request ${method} ${pathname}`);
    });
    const store = useAuthStore();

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
    const store = useAuthStore();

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
    const store = useAuthStore();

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
    const store = useAuthStore();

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
    const store = useAuthStore();

    await store.loginWithPassword({ username: "alice", password: "Passw0rd!x" });
    await expect(store.revokeMySession("sess-1")).rejects.toThrow();
    expect(store.currentUser?.id).toBe("u-alice");
    const cached = JSON.parse(localStorage.getItem(USER_PREVIEW_CACHE_KEY)!);
    expect(cached.value.username).toBe("alice");
  });

  it("requires valid registration and reset challenges", async () => {
    const store = useAuthStore();
    const email = "alice@example.com";
    const registration = { accepted: true, registration_id: "chg_register", expires_in: 600 };
    const reset = { accepted: true, reset_id: "chg_reset", expires_in: 600 };
    const requestRegistration = () =>
      store.requestEmailRegisterCode({ username: "alice", email, password: "test-password" });
    const requestReset = () => store.requestPasswordResetCode({ email });
    let registrationReceipt: unknown = registration;
    let resetReceipt: unknown = reset;
    installFetchRouter((pathname, init) => {
      if (init?.method === "POST") {
        if (pathname === "/v1/auth/email/register/request") {
          return jsonResponse(registrationReceipt);
        }
        if (pathname === "/v1/auth/email/password-reset/request") return jsonResponse(resetReceipt);
      }
      throw new Error(`unexpected request ${pathname}`);
    });

    await expect(requestRegistration()).resolves.toEqual(registration);
    await expect(requestReset()).resolves.toEqual(reset);
    registrationReceipt = { ...registration, accepted: false };
    resetReceipt = { ...reset, expires_in: 0 };
    await expect(requestRegistration()).rejects.toThrow("发送结果无法确认");
    await expect(requestReset()).rejects.toThrow("发送结果无法确认");
  });

  it("password reset verify receipt uses the real { reset: true } shape", async () => {
    installFetchRouter((pathname, init) => {
      const method = init?.method || "GET";
      if (pathname === "/v1/auth/email/password-reset/verify" && method === "POST") {
        return jsonResponse({ reset: true });
      }
      throw new Error(`unexpected request ${method} ${pathname}`);
    });
    const store = useAuthStore();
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
    const store = useAuthStore();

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
    const store = useAuthStore();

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
    const store = useAuthStore();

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
    const store = useAuthStore();

    await store.loginWithPassword({ username: "alice", password: "Passw0rd!x" });
    localStorage.removeItem(USER_PREVIEW_CACHE_KEY);
    dispatchPreviewStorageEvent(null);

    await vi.waitFor(() => expect(store.currentUser).toBeNull());
    expect(store.currentUserPreview).toBeNull();
  });

  it("preview written by another tab switches this tab to that account", async () => {
    installCrossTabRouter(() => jsonResponse(userB));
    const store = useAuthStore();

    await store.loginWithPassword({ username: "alice", password: "Passw0rd!x" });
    writeUserPreviewEntry(userB as User);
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
    const store = useAuthStore();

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
    const store = useAuthStore();

    await store.loginWithPassword({ username: "alice", password: "Passw0rd!x" });
    const pending = store.loadCurrentUser({ force: true });
    writeUserPreviewEntry(userB as User);
    const newValue = localStorage.getItem(USER_PREVIEW_CACHE_KEY);
    dispatchPreviewStorageEvent(newValue);

    await vi.waitFor(() => expect(store.currentUser?.id).toBe("u-bob"));
    lateMeResponse.resolve(jsonResponse(userA));
    await pending;

    expect(store.currentUser?.id).toBe("u-bob");
    expect(store.currentUserPreview?.username).toBe("bob");
  });
});

describe("auth write confirmation and cross-tab signals", () => {
  it("keeps a successful password login after a same-account preview refresh and returns the verified user", async () => {
    const loginResponse = deferred<ReturnType<typeof jsonResponse>>();
    const staleAdmin = { ...userA, role: "admin", account_tier: "admin" };
    const verifiedUser = { ...userA, role: "user", account_tier: "user" };
    let meRequests = 0;
    installAuthRouter({
      login: () => loginResponse.promise,
      me: () => {
        meRequests += 1;
        return jsonResponse(verifiedUser);
      },
    });
    const store = useAuthStore();

    const pending = store.loginWithPassword({ username: "alice", password: "Passw0rd!x" });
    writeUserPreviewEntry(userA as User);
    window.dispatchEvent(
      new StorageEvent("storage", {
        key: USER_PREVIEW_CACHE_KEY,
        newValue: localStorage.getItem(USER_PREVIEW_CACHE_KEY),
        storageArea: localStorage,
      }),
    );
    await vi.waitFor(() => expect(store.currentUser?.id).toBe("u-alice"));
    loginResponse.resolve(jsonResponse({ user: staleAdmin, session: sessionInfo }));

    await expect(pending).resolves.toMatchObject({
      id: "u-alice",
      role: "user",
      account_tier: "user",
    });
    expect(store.currentUser?.role).toBe("user");
    expect(meRequests).toBe(2);
  });

  it("confirms an interleaved login with one unread refresh and ignores the stale read", async () => {
    const staleMe = deferred<unknown>();
    const loginResponse = deferred<ReturnType<typeof jsonResponse>>();
    let meRequests = 0;
    let unreadRequests = 0;
    installAuthRouter({
      login: () => loginResponse.promise,
      me: () => {
        meRequests += 1;
        return meRequests === 1 ? staleMe.promise : jsonResponse(userA);
      },
      unread: () => {
        unreadRequests += 1;
        return jsonResponse({ count: 0 });
      },
    });
    const store = useAuthStore();
    usePluginStore();

    const pending = store.loginWithPassword({ username: "alice", password: "Passw0rd!x" });
    writeUserPreviewEntry(userA as User);
    window.dispatchEvent(
      new StorageEvent("storage", {
        key: USER_PREVIEW_CACHE_KEY,
        newValue: localStorage.getItem(USER_PREVIEW_CACHE_KEY),
        storageArea: localStorage,
      }),
    );
    loginResponse.resolve(jsonResponse({ user: userA, session: sessionInfo }));

    await expect(pending).resolves.toMatchObject({ id: "u-alice" });
    expect(meRequests).toBe(2);
    expect(unreadRequests).toBe(1);
    staleMe.resolve(jsonResponse(userB));
    await flushMicrotasks();
    expect(store.currentUser?.id).toBe("u-alice");
    expect(unreadRequests).toBe(1);
  });

  it("rejects an interleaved login when confirmation reports signed out", async () => {
    const loginResponse = deferred<ReturnType<typeof jsonResponse>>();
    installAuthRouter({
      login: () => loginResponse.promise,
      me: () => jsonResponse({}, 401),
    });
    const store = useAuthStore();

    const pending = store.loginWithPassword({ username: "alice", password: "Passw0rd!x" });
    writeUserPreviewEntry(userA as User);
    window.dispatchEvent(
      new StorageEvent("storage", {
        key: USER_PREVIEW_CACHE_KEY,
        newValue: localStorage.getItem(USER_PREVIEW_CACHE_KEY),
        storageArea: localStorage,
      }),
    );
    await flushMicrotasks();
    loginResponse.resolve(jsonResponse({ user: userA, session: sessionInfo }));

    await expect(pending).rejects.toThrow("登录状态已变化");
    expect(store.currentUser).toBeNull();
  });

  it("keeps a successful password login when an earlier /v1/me query returns 401 first", async () => {
    const firstMe = deferred<unknown>();
    const loginResponse = deferred<ReturnType<typeof jsonResponse>>();
    let meRequests = 0;
    installAuthRouter({
      login: () => loginResponse.promise,
      me: () => {
        meRequests += 1;
        return meRequests === 1 ? firstMe.promise : jsonResponse(userA);
      },
    });
    const store = useAuthStore();

    const staleLoad = store.loadCurrentUser();
    const loginPromise = store.loginWithPassword({ username: "alice", password: "Passw0rd!x" });
    firstMe.resolve(jsonResponse({}, 401));
    await staleLoad;
    loginResponse.resolve(jsonResponse({ user: userA, session: sessionInfo }));

    await expect(loginPromise).resolves.toMatchObject({ id: "u-alice" });
    expect(store.currentUser?.id).toBe("u-alice");
    expect(meRequests).toBe(2);
  });

  it("rejects an older login receipt when a newer login is the confirmed server identity", async () => {
    const aliceResponse = deferred<ReturnType<typeof jsonResponse>>();
    const staleAdmin = { ...userA, role: "admin", account_tier: "admin" };
    installAuthRouter({
      login: (init) => {
        const rawBody = init?.body;
        const payload = JSON.parse(typeof rawBody === "string" ? rawBody : "{}") as {
          username?: string;
        };
        if (payload.username === "bob") return loginReceipt(init);
        return aliceResponse.promise;
      },
      me: () => jsonResponse(userB),
    });
    const store = useAuthStore();

    const aliceLogin = store.loginWithPassword({ username: "alice", password: "Passw0rd!x" });
    await store.loginWithPassword({ username: "bob", password: "Passw0rd!x" });
    aliceResponse.resolve(jsonResponse({ user: staleAdmin, session: sessionInfo }));

    await expect(aliceLogin).rejects.toThrow("登录状态已变化");
    expect(store.currentUser?.id).toBe("u-bob");
    expect(store.currentUser?.role).toBe("user");
    const cached = JSON.parse(localStorage.getItem(USER_PREVIEW_CACHE_KEY)!);
    expect(cached.value.username).toBe("bob");
  });

  it.each(["success", "401", "403", "http", "network", "format"])(
    "ignores a superseded /v1/me read after an invalid profile receipt (%s)",
    async (outcome) => {
      const oldMe = deferred<unknown>();
      let meRequests = 0;
      let profileRequests = 0;
      installAuthRouter({
        me: () => {
          meRequests += 1;
          return meRequests === 1 ? oldMe.promise : jsonResponse(userA);
        },
        unread: () => jsonResponse({ count: 3 }),
        extra: (pathname, init) => {
          if (pathname === "/v1/me/profile" && init?.method === "PATCH") {
            profileRequests += 1;
            return jsonResponse({});
          }
          return undefined;
        },
      });
      const store = useAuthStore();
      const pluginStore = usePluginStore();

      await store.loginWithPassword({ username: "alice", password: "Passw0rd!x" });
      await vi.waitFor(() => expect(pluginStore.unreadNotificationCount).toBe(3));
      const oldLoad = store.loadCurrentUser({ force: true });
      expect(meRequests).toBe(1);
      await expect(store.updateProfile({ bio: "新简介" })).rejects.toThrow("服务器返回异常");
      expect(meRequests).toBe(2);

      if (outcome === "success") {
        oldMe.resolve(jsonResponse(userB));
      } else if (outcome === "401") {
        oldMe.resolve(jsonResponse({}, 401));
      } else if (outcome === "403") {
        oldMe.resolve(jsonResponse({}, 403));
      } else if (outcome === "http") {
        oldMe.resolve(jsonResponse({ error: "boom" }, 500));
      } else if (outcome === "network") {
        oldMe.reject(new Error("offline"));
      } else {
        oldMe.resolve({
          ok: true,
          status: 200,
          json: async () => {
            throw new SyntaxError("bad json");
          },
        });
      }
      await oldLoad;
      await flushMicrotasks();

      expect(profileRequests).toBe(1);
      expect(meRequests).toBe(2);
      expect(store.currentUser?.id).toBe("u-alice");
      expect(store.currentUserError).toBe("");
      expect(pluginStore.unreadNotificationCount).toBe(3);
      const cached = JSON.parse(localStorage.getItem(USER_PREVIEW_CACHE_KEY)!);
      expect(cached.value.username).toBe("alice");
    },
  );

  it("refreshes the unread count when the plugin store is created after identity is confirmed", async () => {
    let unreadRequests = 0;
    installAuthRouter({
      me: () => jsonResponse(userA),
      unread: () => {
        unreadRequests += 1;
        return jsonResponse({ count: 4 });
      },
    });
    const store = useAuthStore();

    await store.loadCurrentUser();
    expect(unreadRequests).toBe(0);

    const pluginStore = usePluginStore();
    await vi.waitFor(() => expect(pluginStore.unreadNotificationCount).toBe(4));
    expect(unreadRequests).toBe(1);
  });

  it("coalesces a normal forced read while still refetching after it settles", async () => {
    const pendingMe = deferred<ReturnType<typeof jsonResponse>>();
    let meRequests = 0;
    installAuthRouter({
      me: () => {
        meRequests += 1;
        return meRequests === 1 ? pendingMe.promise : jsonResponse(userA);
      },
    });
    const store = useAuthStore();

    await store.loginWithPassword({ username: "alice", password: "Passw0rd!x" });
    const first = store.loadCurrentUser({ force: true });
    const second = store.loadCurrentUser({ force: true });
    expect(meRequests).toBe(1);
    pendingMe.resolve(jsonResponse(userA));
    await Promise.all([first, second]);
    expect(meRequests).toBe(1);

    await store.loadCurrentUser();
    expect(meRequests).toBe(1);
    await store.loadCurrentUser({ force: true });
    expect(meRequests).toBe(2);
  });

  it.each(["http", "network"])(
    "does not clear identity or notify when logout fails by %s",
    async (failure) => {
      FakeBroadcastChannel.install();
      installAuthRouter({
        logout: () => {
          if (failure === "network") throw new Error("offline");
          return jsonResponse({ error: "服务器拒绝退出" }, 500);
        },
      });
      const store = useAuthStore();

      await store.loginWithPassword({ username: "alice", password: "Passw0rd!x" });
      const channel = FakeBroadcastChannel.instances[0];
      channel.messages.length = 0;

      await expect(store.logout()).rejects.toThrow();
      expect(store.currentUser?.id).toBe("u-alice");
      const cached = JSON.parse(localStorage.getItem(USER_PREVIEW_CACHE_KEY)!);
      expect(cached.value.username).toBe("alice");
      expect(channel.messages).toEqual([]);
    },
  );

  it("logs out after HTTP success, clears local identity without an extra /v1/me request", async () => {
    FakeBroadcastChannel.install();
    let meRequests = 0;
    installAuthRouter({
      me: () => {
        meRequests += 1;
        return jsonResponse(userA);
      },
    });
    const store = useAuthStore();

    await store.loginWithPassword({ username: "alice", password: "Passw0rd!x" });
    const channel = FakeBroadcastChannel.instances[0];
    channel.messages.length = 0;

    await expect(store.logout()).resolves.toBeUndefined();
    expect(store.currentUser).toBeNull();
    expect(store.currentUserPreview).toBeNull();
    expect(localStorage.getItem(USER_PREVIEW_CACHE_KEY)).toBeNull();
    expect(meRequests).toBe(0);
    expect(channel.messages).toEqual([]);
  });

  it("returns false from an interleaved logout and keeps the new account confirmed by /v1/me", async () => {
    FakeBroadcastChannel.install();
    const logoutResponse = deferred<ReturnType<typeof noContentResponse>>();
    let meRequests = 0;
    installAuthRouter({
      logout: () => logoutResponse.promise,
      me: () => {
        meRequests += 1;
        return jsonResponse(userB);
      },
    });
    const store = useAuthStore();

    await store.loginWithPassword({ username: "alice", password: "Passw0rd!x" });
    const channel = FakeBroadcastChannel.instances[0];
    channel.messages.length = 0;
    const pending = store.logout();
    await store.loginWithPassword({ username: "bob", password: "Passw0rd!x" });
    logoutResponse.resolve(noContentResponse());

    await expect(pending).resolves.toBe(false);
    expect(store.currentUser?.id).toBe("u-bob");
    const cached = JSON.parse(localStorage.getItem(USER_PREVIEW_CACHE_KEY)!);
    expect(cached.value.username).toBe("bob");
    expect(meRequests).toBe(1);
    expect(channel.messages).toEqual([]);
  });

  it("clears the new local account when an interleaved logout is confirmed signed out", async () => {
    FakeBroadcastChannel.install();
    const logoutResponse = deferred<ReturnType<typeof noContentResponse>>();
    let meRequests = 0;
    installAuthRouter({
      logout: () => logoutResponse.promise,
      me: () => {
        meRequests += 1;
        return jsonResponse({}, 401);
      },
    });
    const store = useAuthStore();

    await store.loginWithPassword({ username: "alice", password: "Passw0rd!x" });
    const channel = FakeBroadcastChannel.instances[0];
    channel.messages.length = 0;
    const pending = store.logout();
    await store.loginWithPassword({ username: "bob", password: "Passw0rd!x" });
    logoutResponse.resolve(noContentResponse());

    await expect(pending).resolves.toBeUndefined();
    expect(store.currentUser).toBeNull();
    expect(store.currentUserPreview).toBeNull();
    expect(meRequests).toBe(1);
    expect(channel.messages).toEqual([]);
  });

  it("returns null for an outdated current-session revoke and keeps the new account", async () => {
    FakeBroadcastChannel.install();
    const revokeResponse = deferred<unknown>();
    let meRequests = 0;
    installAuthRouter({
      me: () => {
        meRequests += 1;
        return jsonResponse(userB);
      },
      extra: (pathname, init) => {
        if (pathname === "/v1/me/sessions/sess-old" && init?.method === "DELETE") {
          return revokeResponse.promise;
        }
        return undefined;
      },
    });
    const store = useAuthStore();

    await store.loginWithPassword({ username: "alice", password: "Passw0rd!x" });
    const channel = FakeBroadcastChannel.instances[0];
    channel.messages.length = 0;
    const pending = store.revokeMySession("sess-old");
    await store.loginWithPassword({ username: "bob", password: "Passw0rd!x" });
    revokeResponse.resolve(jsonResponse({ revoked: true, is_current: true }));

    await expect(pending).resolves.toBeNull();
    expect(store.currentUser?.id).toBe("u-bob");
    const cached = JSON.parse(localStorage.getItem(USER_PREVIEW_CACHE_KEY)!);
    expect(cached.value.username).toBe("bob");
    expect(meRequests).toBe(1);
    expect(channel.messages).toEqual([]);
  });

  it("revokes the current session after HTTP success without an extra /v1/me request", async () => {
    FakeBroadcastChannel.install();
    let meRequests = 0;
    installAuthRouter({
      me: () => {
        meRequests += 1;
        return jsonResponse(userA);
      },
      extra: (pathname, init) => {
        if (pathname === "/v1/me/sessions/sess-old" && init?.method === "DELETE") {
          return jsonResponse({ revoked: true, is_current: true });
        }
        return undefined;
      },
    });
    const store = useAuthStore();

    await store.loginWithPassword({ username: "alice", password: "Passw0rd!x" });
    const channel = FakeBroadcastChannel.instances[0];
    channel.messages.length = 0;

    await expect(store.revokeMySession("sess-old")).resolves.toEqual({
      revoked: true,
      is_current: true,
    });
    expect(store.currentUser).toBeNull();
    expect(store.currentUserPreview).toBeNull();
    expect(meRequests).toBe(0);
    expect(channel.messages).toEqual([]);
  });

  it("confirms the same account before revoking other sessions", async () => {
    let meRequests = 0;
    let revokeRequests = 0;
    installAuthRouter({
      me: () => {
        meRequests += 1;
        return jsonResponse(userA);
      },
      extra: (pathname, init) => {
        if (pathname === "/v1/me/sessions/revoke-others" && init?.method === "POST") {
          revokeRequests += 1;
          return jsonResponse({ revoked_count: 2 });
        }
        return undefined;
      },
    });
    const store = useAuthStore();

    await store.loginWithPassword({ username: "alice", password: "Passw0rd!x" });
    const request = vi.fn((_name: string, options: unknown, task?: unknown) => {
      const callback = (typeof options === "function" ? options : task) as (
        lock: object,
      ) => unknown;
      return Promise.resolve(callback({}));
    });
    vi.stubGlobal("navigator", { locks: { request } });

    await expect(store.revokeOtherSessions()).resolves.toEqual({ revoked_count: 2 });
    expect(request.mock.calls[0]?.[0]).toBe("astrhub_auth_session");
    expect(request.mock.calls[0]?.[1]).toEqual({ mode: "exclusive" });
    expect(meRequests).toBe(1);
    expect(revokeRequests).toBe(1);
  });

  it.each(["401", "different-user"])(
    "returns null without revoking other sessions when confirmation is %s",
    async (failure) => {
      let revokeRequests = 0;
      installAuthRouter({
        me: () => (failure === "401" ? jsonResponse({}, 401) : jsonResponse(userB)),
        extra: (pathname, init) => {
          if (pathname === "/v1/me/sessions/revoke-others" && init?.method === "POST") {
            revokeRequests += 1;
            return jsonResponse({ revoked_count: 1 });
          }
          return undefined;
        },
      });
      const store = useAuthStore();

      await store.loginWithPassword({ username: "alice", password: "Passw0rd!x" });
      await expect(store.revokeOtherSessions()).resolves.toBeNull();
      expect(revokeRequests).toBe(0);
    },
  );

  it.each([
    ["http", "验证登录状态失败（HTTP 500）"],
    ["network", "网络异常，暂时无法验证登录状态"],
    ["format", "服务器返回异常，请刷新页面确认结果"],
  ] as const)(
    "throws with the confirmation failure when revoking other sessions fails by %s",
    async (failure, message) => {
      let revokeRequests = 0;
      installAuthRouter({
        me: () => {
          if (failure === "http") return jsonResponse({}, 500);
          if (failure === "network") throw new Error("offline");
          return jsonResponse({});
        },
        extra: (pathname, init) => {
          if (pathname === "/v1/me/sessions/revoke-others" && init?.method === "POST") {
            revokeRequests += 1;
            return jsonResponse({ revoked_count: 1 });
          }
          return undefined;
        },
      });
      const store = useAuthStore();

      await store.loginWithPassword({ username: "alice", password: "Passw0rd!x" });
      await expect(store.revokeOtherSessions()).rejects.toThrow(message);
      expect(revokeRequests).toBe(0);
    },
  );

  it("returns null for an outdated revoke-other-sessions confirmation", async () => {
    const staleMe = deferred<unknown>();
    let revokeRequests = 0;
    installAuthRouter({
      me: () => staleMe.promise,
      extra: (pathname, init) => {
        if (pathname === "/v1/me/sessions/revoke-others" && init?.method === "POST") {
          revokeRequests += 1;
          return jsonResponse({ revoked_count: 1 });
        }
        return undefined;
      },
    });
    const store = useAuthStore();

    await store.loginWithPassword({ username: "alice", password: "Passw0rd!x" });
    const pending = store.revokeOtherSessions();
    await store.loginWithPassword({ username: "bob", password: "Passw0rd!x" });
    staleMe.resolve(jsonResponse(userA));

    await expect(pending).resolves.toBeNull();
    expect(revokeRequests).toBe(0);
  });

  it.each(["logout", "revokeMySession"] as const)(
    "rejects %s promptly when the session lock is busy",
    async (action) => {
      let destructiveRequests = 0;
      installAuthRouter({
        logout: () => {
          destructiveRequests += 1;
          return noContentResponse();
        },
        extra: (pathname, init) => {
          if (pathname === "/v1/me/sessions/sess-old" && init?.method === "DELETE") {
            destructiveRequests += 1;
            return jsonResponse({ revoked: true, is_current: true });
          }
          return undefined;
        },
      });
      const store = useAuthStore();
      await store.loginWithPassword({ username: "alice", password: "Passw0rd!x" });

      const request = vi.fn((_name: string, options: unknown, task?: unknown) => {
        const callback = (typeof options === "function" ? options : task) as (
          lock: null,
        ) => unknown;
        return Promise.resolve().then(() => callback(null));
      });
      vi.stubGlobal("navigator", { locks: { request } });

      await expect(
        action === "logout" ? store.logout() : store.revokeMySession("sess-old"),
      ).rejects.toThrow("登录状态正在变化，请稍后重试");
      expect(request.mock.calls[0]?.[1]).toMatchObject({
        mode: "exclusive",
        ifAvailable: true,
      });
      expect(destructiveRequests).toBe(0);
      expect(store.currentUser?.id).toBe("u-alice");
    },
  );

  it("waits for a busy session lock before logging out when asked to", async () => {
    FakeBroadcastChannel.install();
    const locks = new FakeLockManager();
    vi.stubGlobal("navigator", { locks });
    let logoutRequests = 0;
    let meRequests = 0;
    installAuthRouter({
      logout: () => {
        logoutRequests += 1;
        return noContentResponse();
      },
      me: () => {
        meRequests += 1;
        return jsonResponse(userA);
      },
    });
    const store = useAuthStore();
    await store.loginWithPassword({ username: "alice", password: "Passw0rd!x" });
    const release = deferred<void>();
    const holder = locks.request("astrhub_auth_session", () => release.promise);

    const pending = store.logout({ waitForLock: true });
    await expect(store.logout()).rejects.toThrow("登录状态正在变化，请稍后重试");
    expect(logoutRequests).toBe(0);
    release.resolve();
    await holder;

    await expect(pending).resolves.toBeUndefined();
    expect(logoutRequests).toBe(1);
    expect(meRequests).toBe(1);
    expect(store.currentUser).toBeNull();
  });

  it.each([
    { name: "another account", me: () => jsonResponse(userB), outcome: "false", userId: "u-bob" },
    {
      name: "a signed-out session",
      me: () => jsonResponse({}, 401),
      outcome: "false",
      userId: null,
    },
    {
      name: "an unconfirmed identity",
      me: () => jsonResponse({}, 500),
      outcome: "throw",
      userId: "u-alice",
    },
  ])(
    "aborts a lock-waiting logout when /v1/me reports $name after the lock is released",
    async ({ me, outcome, userId }) => {
      FakeBroadcastChannel.install();
      const locks = new FakeLockManager();
      vi.stubGlobal("navigator", { locks });
      let logoutRequests = 0;
      let meRequests = 0;
      installAuthRouter({
        logout: () => {
          logoutRequests += 1;
          return noContentResponse();
        },
        me: () => {
          meRequests += 1;
          return me();
        },
      });
      const store = useAuthStore();
      await store.loginWithPassword({ username: "alice", password: "Passw0rd!x" });
      const release = deferred<void>();
      const holder = locks.request("astrhub_auth_session", () => release.promise);
      const pending = store.logout({ waitForLock: true });
      expect(store.currentUser?.id).toBe("u-alice");
      release.resolve();
      await holder;

      if (outcome === "false") {
        await expect(pending).resolves.toBe(false);
      } else {
        await expect(pending).rejects.toThrow("验证登录状态失败（HTTP 500）");
      }
      expect(logoutRequests).toBe(0);
      expect(meRequests).toBe(1);
      expect(store.currentUser?.id ?? null).toBe(userId);
    },
  );

  it("notifies other tabs on login even when the preview cache is unchanged", async () => {
    FakeBroadcastChannel.install();
    writeUserPreviewEntry(userA as User);
    const before = localStorage.getItem(USER_PREVIEW_CACHE_KEY);
    installAuthRouter();
    const store = useAuthStore();
    const channel = FakeBroadcastChannel.instances[0];

    await store.loginWithPassword({ username: "alice", password: "Passw0rd!x" });
    expect(localStorage.getItem(USER_PREVIEW_CACHE_KEY)).toBe(before);
    expect(channel.messages).toEqual([null]);
  });

  it("notifies other tabs on login when the preview cache write fails", async () => {
    FakeBroadcastChannel.install();
    const setItem = vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new Error("storage full");
    });
    try {
      installAuthRouter();
      const store = useAuthStore();
      const channel = FakeBroadcastChannel.instances[0];

      await store.loginWithPassword({ username: "alice", password: "Passw0rd!x" });
      expect(channel.messages).toEqual([null]);
    } finally {
      setItem.mockRestore();
    }
  });

  it("notifies other tabs on logout even when the preview cache key is absent", async () => {
    FakeBroadcastChannel.install();
    installAuthRouter();
    const store = useAuthStore();

    await store.loginWithPassword({ username: "alice", password: "Passw0rd!x" });
    const channel = FakeBroadcastChannel.instances[0];
    localStorage.removeItem(USER_PREVIEW_CACHE_KEY);
    channel.messages.length = 0;

    await store.logout();
    expect(store.currentUser).toBeNull();
    expect(channel.messages).toEqual([null]);
  });

  it("reloads identity from a cross-tab signal without broadcasting back", async () => {
    FakeBroadcastChannel.install();
    let meRequests = 0;
    installAuthRouter({
      me: () => {
        meRequests += 1;
        return jsonResponse(userB);
      },
    });
    const store = useAuthStore();

    await store.loginWithPassword({ username: "alice", password: "Passw0rd!x" });
    const channel = FakeBroadcastChannel.instances[0];
    channel.messages.length = 0;
    channel.receive(null);

    await vi.waitFor(() => expect(store.currentUser?.id).toBe("u-bob"));
    expect(meRequests).toBe(1);
    expect(channel.messages).toEqual([]);
  });

  it("lets a later cross-tab notification supersede an older identity read", async () => {
    FakeBroadcastChannel.install();
    const oldMe = deferred<unknown>();
    let meRequests = 0;
    installAuthRouter({
      me: () => {
        meRequests += 1;
        return meRequests === 1 ? oldMe.promise : jsonResponse(userB);
      },
    });
    const store = useAuthStore();

    await store.loginWithPassword({ username: "alice", password: "Passw0rd!x" });
    const channel = FakeBroadcastChannel.instances[0];
    window.dispatchEvent(
      new StorageEvent("storage", {
        key: USER_PREVIEW_CACHE_KEY,
        newValue: localStorage.getItem(USER_PREVIEW_CACHE_KEY),
        storageArea: localStorage,
      }),
    );
    expect(meRequests).toBe(1);
    channel.receive(null);
    expect(meRequests).toBe(2);

    await vi.waitFor(() => expect(store.currentUser?.id).toBe("u-bob"));
    oldMe.resolve(jsonResponse(userA));
    await flushMicrotasks();

    expect(store.currentUser?.id).toBe("u-bob");
    const cached = JSON.parse(localStorage.getItem(USER_PREVIEW_CACHE_KEY)!);
    expect(cached.value.username).toBe("bob");
    expect(meRequests).toBe(2);
  });

  it("keeps the same account when an interleaved logout confirmation fails", async () => {
    const logoutResponse = deferred<ReturnType<typeof noContentResponse>>();
    let meRequests = 0;
    installAuthRouter({
      logout: () => logoutResponse.promise,
      me: () => {
        meRequests += 1;
        return jsonResponse({}, 500);
      },
    });
    const store = useAuthStore();

    await store.loginWithPassword({ username: "alice", password: "Passw0rd!x" });
    const pending = store.logout();
    await store.loginWithPassword({ username: "alice", password: "Passw0rd!x" });
    logoutResponse.resolve(noContentResponse());

    await expect(pending).resolves.toBe(false);
    expect(store.currentUser?.id).toBe("u-alice");
    const cached = JSON.parse(localStorage.getItem(USER_PREVIEW_CACHE_KEY)!);
    expect(cached.value.username).toBe("alice");
    expect(meRequests).toBe(1);
  });

  it("returns null without clearing identity when an interleaved revoke confirmation fails", async () => {
    const revokeResponse = deferred<unknown>();
    let meRequests = 0;
    installAuthRouter({
      me: () => {
        meRequests += 1;
        return jsonResponse({}, 503);
      },
      extra: (pathname, init) => {
        if (pathname === "/v1/me/sessions/sess-old" && init?.method === "DELETE") {
          return revokeResponse.promise;
        }
        return undefined;
      },
    });
    const store = useAuthStore();

    await store.loginWithPassword({ username: "alice", password: "Passw0rd!x" });
    const pending = store.revokeMySession("sess-old");
    await store.loginWithPassword({ username: "alice", password: "Passw0rd!x" });
    revokeResponse.resolve(jsonResponse({ revoked: true, is_current: true }));

    await expect(pending).resolves.toBeNull();
    expect(store.currentUser?.id).toBe("u-alice");
    const cached = JSON.parse(localStorage.getItem(USER_PREVIEW_CACHE_KEY)!);
    expect(cached.value.username).toBe("alice");
    expect(meRequests).toBe(1);
  });

  it("does not treat a superseded 401 confirmation as signed out during logout", async () => {
    FakeBroadcastChannel.install();
    const logoutResponse = deferred<ReturnType<typeof noContentResponse>>();
    const oldConfirm = deferred<unknown>();
    let meRequests = 0;
    installAuthRouter({
      logout: () => logoutResponse.promise,
      me: () => {
        meRequests += 1;
        return meRequests === 1 ? oldConfirm.promise : jsonResponse(userB);
      },
    });
    const store = useAuthStore();

    await store.loginWithPassword({ username: "alice", password: "Passw0rd!x" });
    const channel = FakeBroadcastChannel.instances[0];
    const pending = store.logout();
    await store.loginWithPassword({ username: "bob", password: "Passw0rd!x" });
    logoutResponse.resolve(noContentResponse());
    await vi.waitFor(() => expect(meRequests).toBe(1));
    channel.receive(null);
    await vi.waitFor(() => expect(meRequests).toBe(2));
    oldConfirm.resolve(jsonResponse({}, 401));

    await expect(pending).resolves.toBe(false);
    expect(store.currentUser?.id).toBe("u-bob");
    const cached = JSON.parse(localStorage.getItem(USER_PREVIEW_CACHE_KEY)!);
    expect(cached.value.username).toBe("bob");
  });

  it("releases the cross-tab channel and storage listener when pinia is disposed", async () => {
    FakeBroadcastChannel.install();
    let meRequests = 0;
    installAuthRouter({
      me: () => {
        meRequests += 1;
        return jsonResponse(userB);
      },
    });
    const store = useAuthStore();

    await store.loginWithPassword({ username: "alice", password: "Passw0rd!x" });
    const channel = FakeBroadcastChannel.instances[0];
    disposePinia(activePinia!);
    activePinia = null;

    expect(channel.closed).toBe(true);
    expect(channel.onmessage).toBeNull();
    channel.receive(null);
    writeUserPreviewEntry(userB as User);
    window.dispatchEvent(
      new StorageEvent("storage", {
        key: USER_PREVIEW_CACHE_KEY,
        newValue: localStorage.getItem(USER_PREVIEW_CACHE_KEY),
        storageArea: localStorage,
      }),
    );
    await flushMicrotasks();
    expect(meRequests).toBe(0);
    expect(store.currentUser?.id).toBe("u-alice");
    vi.unstubAllGlobals();
  });

  it.each(["logout", "revokeMySession", "revokeOtherSessions"] as const)(
    "executes %s after a same-account cross-tab refresh while waiting for the session lock",
    async (action) => {
      FakeBroadcastChannel.install();
      let destructiveRequests = 0;
      let meRequests = 0;
      installAuthRouter({
        me: () => {
          meRequests += 1;
          return jsonResponse(userA);
        },
        logout: () => {
          destructiveRequests += 1;
          return noContentResponse();
        },
        extra: (pathname, init) => {
          if (pathname === "/v1/me/sessions/sess-old" && init?.method === "DELETE") {
            destructiveRequests += 1;
            return jsonResponse({ revoked: true, is_current: true });
          }
          if (pathname === "/v1/me/sessions/revoke-others" && init?.method === "POST") {
            destructiveRequests += 1;
            return jsonResponse({ revoked_count: 2 });
          }
          return undefined;
        },
      });
      const store = useAuthStore();
      await store.loginWithPassword({ username: "alice", password: "Passw0rd!x" });
      const channel = FakeBroadcastChannel.instances[0];
      const locks = installQueuedSessionLock();
      const pending =
        action === "logout"
          ? store.logout()
          : action === "revokeMySession"
            ? store.revokeMySession("sess-old")
            : store.revokeOtherSessions();

      expect(locks.pendingCount()).toBe(1);
      channel.receive(null);
      await vi.waitFor(() => expect(meRequests).toBe(1));
      await flushMicrotasks();
      await locks.releaseNext();

      if (action === "logout") {
        await expect(pending).resolves.toBeUndefined();
        expect(store.currentUser).toBeNull();
      } else if (action === "revokeMySession") {
        await expect(pending).resolves.toEqual({ revoked: true, is_current: true });
        expect(store.currentUser).toBeNull();
      } else {
        await expect(pending).resolves.toEqual({ revoked_count: 2 });
        expect(meRequests).toBe(2);
      }
      expect(destructiveRequests).toBe(1);
    },
  );

  it.each(["logout", "revokeMySession", "revokeOtherSessions"] as const)(
    "silently cancels %s when the account switches while waiting for the session lock",
    async (action) => {
      FakeBroadcastChannel.install();
      let destructiveRequests = 0;
      let meRequests = 0;
      installAuthRouter({
        me: () => {
          meRequests += 1;
          return jsonResponse(userB);
        },
        logout: () => {
          destructiveRequests += 1;
          return noContentResponse();
        },
        extra: (pathname, init) => {
          if (pathname === "/v1/me/sessions/sess-old" && init?.method === "DELETE") {
            destructiveRequests += 1;
            return jsonResponse({ revoked: true, is_current: true });
          }
          if (pathname === "/v1/me/sessions/revoke-others" && init?.method === "POST") {
            destructiveRequests += 1;
            return jsonResponse({ revoked_count: 2 });
          }
          return undefined;
        },
      });
      const store = useAuthStore();
      await store.loginWithPassword({ username: "alice", password: "Passw0rd!x" });
      const channel = FakeBroadcastChannel.instances[0];
      const locks = installQueuedSessionLock();
      const pending =
        action === "logout"
          ? store.logout()
          : action === "revokeMySession"
            ? store.revokeMySession("sess-old")
            : store.revokeOtherSessions();

      expect(locks.pendingCount()).toBe(1);
      channel.receive(null);
      await vi.waitFor(() => expect(store.currentUser?.id).toBe("u-bob"));
      await locks.releaseNext();

      if (action === "logout") {
        await expect(pending).resolves.toBe(false);
      } else {
        await expect(pending).resolves.toBeNull();
      }
      expect(destructiveRequests).toBe(0);
      expect(store.currentUser?.id).toBe("u-bob");
      expect(meRequests).toBe(1);
    },
  );

  it("waits for a newer same-account confirmation instead of failing an interleaved login", async () => {
    FakeBroadcastChannel.install();
    const loginResponse = deferred<ReturnType<typeof jsonResponse>>();
    const confirmMe = deferred<unknown>();
    let meRequests = 0;
    installAuthRouter({
      login: () => loginResponse.promise,
      me: () => {
        meRequests += 1;
        if (meRequests === 1) return jsonResponse(userA);
        if (meRequests === 2) return confirmMe.promise;
        return jsonResponse(userA);
      },
    });
    const store = useAuthStore();
    const channel = FakeBroadcastChannel.instances[0];
    const pending = store.loginWithPassword({ username: "alice", password: "Passw0rd!x" });

    channel.receive(null);
    await vi.waitFor(() => expect(meRequests).toBe(1));
    await flushMicrotasks();
    loginResponse.resolve(jsonResponse({ user: userA, session: sessionInfo }));
    await vi.waitFor(() => expect(meRequests).toBe(2));
    channel.receive(null);
    await vi.waitFor(() => expect(meRequests).toBe(3));
    await flushMicrotasks();
    confirmMe.resolve(jsonResponse({}, 401));

    await expect(pending).resolves.toMatchObject({ id: "u-alice" });
    expect(store.currentUser?.id).toBe("u-alice");
    expect(meRequests).toBe(3);
  });

  it("rejects an interleaved login when the newer confirmation reports another account", async () => {
    FakeBroadcastChannel.install();
    const loginResponse = deferred<ReturnType<typeof jsonResponse>>();
    const confirmMe = deferred<unknown>();
    let meRequests = 0;
    installAuthRouter({
      login: () => loginResponse.promise,
      me: () => {
        meRequests += 1;
        if (meRequests === 1) return jsonResponse(userA);
        if (meRequests === 2) return confirmMe.promise;
        return jsonResponse(userB);
      },
    });
    const store = useAuthStore();
    const channel = FakeBroadcastChannel.instances[0];
    const pending = store.loginWithPassword({ username: "alice", password: "Passw0rd!x" });

    channel.receive(null);
    await vi.waitFor(() => expect(meRequests).toBe(1));
    await flushMicrotasks();
    loginResponse.resolve(jsonResponse({ user: userA, session: sessionInfo }));
    await vi.waitFor(() => expect(meRequests).toBe(2));
    channel.receive(null);
    await vi.waitFor(() => expect(meRequests).toBe(3));
    confirmMe.resolve(jsonResponse({}, 401));

    await expect(pending).rejects.toThrow("登录状态已变化，请重新登录");
    expect(store.currentUser?.id).toBe("u-bob");
    const cached = JSON.parse(localStorage.getItem(USER_PREVIEW_CACHE_KEY)!);
    expect(cached.value.username).toBe("bob");
  });

  it("keeps following when the followed confirmation is superseded again", async () => {
    FakeBroadcastChannel.install();
    const loginResponse = deferred<ReturnType<typeof jsonResponse>>();
    const confirmMe = deferred<unknown>();
    const followedMe = deferred<unknown>();
    let meRequests = 0;
    installAuthRouter({
      login: () => loginResponse.promise,
      me: () => {
        meRequests += 1;
        if (meRequests === 1) return jsonResponse(userA);
        if (meRequests === 2) return confirmMe.promise;
        if (meRequests === 3) return followedMe.promise;
        return jsonResponse(userA);
      },
    });
    const store = useAuthStore();
    const channel = FakeBroadcastChannel.instances[0];
    const pending = store.loginWithPassword({ username: "alice", password: "Passw0rd!x" });

    channel.receive(null);
    await vi.waitFor(() => expect(meRequests).toBe(1));
    await flushMicrotasks();
    loginResponse.resolve(jsonResponse({ user: userA, session: sessionInfo }));
    await vi.waitFor(() => expect(meRequests).toBe(2));
    channel.receive(null);
    await vi.waitFor(() => expect(meRequests).toBe(3));
    confirmMe.resolve(jsonResponse({}, 401));
    await new Promise((resolve) => setTimeout(resolve, 0));
    channel.receive(null);
    await vi.waitFor(() => expect(meRequests).toBe(4));
    followedMe.resolve(jsonResponse(userA));

    await expect(pending).resolves.toMatchObject({ id: "u-alice" });
    expect(store.currentUser?.id).toBe("u-alice");
    expect(meRequests).toBe(4);
  });

  it("rejects an interleaved login when a twice-followed confirmation reports another account", async () => {
    FakeBroadcastChannel.install();
    const loginResponse = deferred<ReturnType<typeof jsonResponse>>();
    const confirmMe = deferred<unknown>();
    const followedMe = deferred<unknown>();
    let meRequests = 0;
    installAuthRouter({
      login: () => loginResponse.promise,
      me: () => {
        meRequests += 1;
        if (meRequests === 1) return jsonResponse(userA);
        if (meRequests === 2) return confirmMe.promise;
        if (meRequests === 3) return followedMe.promise;
        return jsonResponse(userB);
      },
    });
    const store = useAuthStore();
    const channel = FakeBroadcastChannel.instances[0];
    const pending = store.loginWithPassword({ username: "alice", password: "Passw0rd!x" });

    channel.receive(null);
    await vi.waitFor(() => expect(meRequests).toBe(1));
    await flushMicrotasks();
    loginResponse.resolve(jsonResponse({ user: userA, session: sessionInfo }));
    await vi.waitFor(() => expect(meRequests).toBe(2));
    channel.receive(null);
    await vi.waitFor(() => expect(meRequests).toBe(3));
    confirmMe.resolve(jsonResponse({}, 401));
    await new Promise((resolve) => setTimeout(resolve, 0));
    channel.receive(null);
    await vi.waitFor(() => expect(meRequests).toBe(4));
    followedMe.resolve(jsonResponse(userA));

    await expect(pending).rejects.toThrow("登录状态已变化，请重新登录");
    expect(store.currentUser?.id).toBe("u-bob");
    const cached = JSON.parse(localStorage.getItem(USER_PREVIEW_CACHE_KEY)!);
    expect(cached.value.username).toBe("bob");
  });

  it("clears the account signed out by /v1/me after following two superseded logout confirmations", async () => {
    FakeBroadcastChannel.install();
    const logoutResponse = deferred<ReturnType<typeof noContentResponse>>();
    const confirmMe = deferred<unknown>();
    const followedMe = deferred<unknown>();
    let meRequests = 0;
    installAuthRouter({
      logout: () => logoutResponse.promise,
      me: () => {
        meRequests += 1;
        if (meRequests === 1) return confirmMe.promise;
        if (meRequests === 2) return followedMe.promise;
        return jsonResponse({}, 401);
      },
    });
    const store = useAuthStore();

    await store.loginWithPassword({ username: "alice", password: "Passw0rd!x" });
    const channel = FakeBroadcastChannel.instances[0];
    channel.messages.length = 0;
    const pending = store.logout();
    await store.loginWithPassword({ username: "bob", password: "Passw0rd!x" });
    logoutResponse.resolve(noContentResponse());
    await vi.waitFor(() => expect(meRequests).toBe(1));
    channel.receive(null);
    await vi.waitFor(() => expect(meRequests).toBe(2));
    confirmMe.resolve(jsonResponse(userB));
    await new Promise((resolve) => setTimeout(resolve, 0));
    channel.receive(null);
    await vi.waitFor(() => expect(meRequests).toBe(3));
    followedMe.resolve(jsonResponse(userB));

    await expect(pending).resolves.toBeUndefined();
    expect(store.currentUser).toBeNull();
    expect(store.currentUserPreview).toBeNull();
    expect(meRequests).toBe(3);
    expect(channel.messages).toEqual([]);
  });

  it("notifies other tabs after an invalid receipt confirms a new identity with an unchanged preview", async () => {
    FakeBroadcastChannel.install();
    let meRequests = 0;
    installAuthRouter({
      me: () => {
        meRequests += 1;
        return jsonResponse(userB);
      },
      extra: (pathname, init) => {
        if (pathname === "/v1/me/profile" && init?.method === "PATCH") return jsonResponse({});
        return undefined;
      },
    });
    const store = useAuthStore();
    await store.loginWithPassword({ username: "alice", password: "Passw0rd!x" });
    const channel = FakeBroadcastChannel.instances[0];
    channel.messages.length = 0;
    writeUserPreviewEntry(userB as User);

    await expect(store.updateProfile({ bio: "新简介" })).rejects.toThrow("服务器返回异常");
    await vi.waitFor(() => expect(store.currentUser?.id).toBe("u-bob"));
    await vi.waitFor(() => expect(channel.messages).toEqual([null]));
    expect(meRequests).toBe(1);
    expect(store.currentUserError).toBe("");
  });

  it("notifies other tabs when a stale preview from another tab makes this cache write fail", async () => {
    FakeBroadcastChannel.install();
    installAuthRouter();
    const store = useAuthStore();
    const channel = FakeBroadcastChannel.instances[0];
    const locks = installQueuedPreviewLock();
    const pending = store.loginWithPassword({ username: "bob", password: "Passw0rd!x" });

    await vi.waitFor(() => expect(locks.pendingCount()).toBe(1));
    localStorage.setItem(
      USER_PREVIEW_CACHE_KEY,
      JSON.stringify({ version: 1, savedAt: Date.now(), value: { username: "alice" } }),
    );
    const setItem = vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new Error("storage full");
    });
    try {
      await locks.releaseNext();
      await pending;
      await vi.waitFor(() => expect(channel.messages).toEqual([null]));
      expect(store.currentUser?.id).toBe("u-bob");
      const cached = JSON.parse(localStorage.getItem(USER_PREVIEW_CACHE_KEY)!);
      expect(cached.value.username).toBe("alice");
    } finally {
      setItem.mockRestore();
    }
  });

  it("releases an interleaved login without waiting for the superseded confirmation", async () => {
    FakeBroadcastChannel.install();
    vi.stubGlobal("navigator", { locks: new FakeLockManager() });
    const loginResponse = deferred<ReturnType<typeof jsonResponse>>();
    const confirmMe = deferred<unknown>();
    let meRequests = 0;
    let logoutRequests = 0;
    installAuthRouter({
      login: () => loginResponse.promise,
      logout: () => {
        logoutRequests += 1;
        return noContentResponse();
      },
      me: () => {
        meRequests += 1;
        if (meRequests === 1) return jsonResponse(userA);
        if (meRequests === 2) return confirmMe.promise;
        return jsonResponse(userA);
      },
    });
    const store = useAuthStore();
    const channel = FakeBroadcastChannel.instances[0];
    const loginPromise = store.loginWithPassword({ username: "alice", password: "Passw0rd!x" });
    try {
      channel.receive(null);
      await vi.waitFor(() => expect(meRequests).toBe(1));
      await flushMicrotasks();
      loginResponse.resolve(jsonResponse({ user: userA, session: sessionInfo }));
      await vi.waitFor(() => expect(meRequests).toBe(2));
      channel.receive(null);
      await vi.waitFor(() => expect(meRequests).toBe(3));
      await flushMicrotasks();

      const user = await withTimeout(loginPromise, "interleaved login");
      expect(user.id).toBe("u-alice");
      await expect(withTimeout(store.logout(), "logout")).resolves.toBeUndefined();
      expect(logoutRequests).toBe(1);
      expect(store.currentUser).toBeNull();
    } finally {
      confirmMe.resolve(jsonResponse(userA));
      await flushMicrotasks();
      vi.unstubAllGlobals();
    }
    expect(store.currentUser).toBeNull();
    expect(localStorage.getItem(USER_PREVIEW_CACHE_KEY)).toBeNull();
  });

  it("resolves an interleaved login before logout when the newer confirmation arrives first", async () => {
    FakeBroadcastChannel.install();
    const loginResponse = deferred<ReturnType<typeof jsonResponse>>();
    const confirmMe = deferred<unknown>();
    let meRequests = 0;
    installAuthRouter({
      login: () => loginResponse.promise,
      me: () => {
        meRequests += 1;
        if (meRequests === 1) return jsonResponse(userA);
        if (meRequests === 2) return confirmMe.promise;
        return jsonResponse(userA);
      },
    });
    const store = useAuthStore();
    const channel = FakeBroadcastChannel.instances[0];
    const loginPromise = store.loginWithPassword({ username: "alice", password: "Passw0rd!x" });
    try {
      channel.receive(null);
      await vi.waitFor(() => expect(meRequests).toBe(1));
      await vi.waitFor(() => expect(store.currentUser?.id).toBe("u-alice"));
      loginResponse.resolve(jsonResponse({ user: userA, session: sessionInfo }));
      await vi.waitFor(() => expect(meRequests).toBe(2));
      channel.receive(null);
      await vi.waitFor(() => expect(meRequests).toBe(3));
      await flushMicrotasks();

      const user = await withTimeout(loginPromise, "interleaved login");
      expect(user.id).toBe("u-alice");
      expect(store.currentUser?.id).toBe("u-alice");
      await expect(withTimeout(store.logout(), "logout")).resolves.toBeUndefined();
      expect(store.currentUser).toBeNull();
      expect(localStorage.getItem(USER_PREVIEW_CACHE_KEY)).toBeNull();
    } finally {
      confirmMe.resolve(jsonResponse(userA));
      await flushMicrotasks();
      vi.unstubAllGlobals();
    }
    expect(store.currentUser).toBeNull();
    expect(localStorage.getItem(USER_PREVIEW_CACHE_KEY)).toBeNull();
  });

  it("rejects a login whose confirmation arrives only after logout", async () => {
    FakeBroadcastChannel.install();
    const loginResponse = deferred<ReturnType<typeof jsonResponse>>();
    const signalMe = deferred<unknown>();
    const confirmMe = deferred<unknown>();
    let meRequests = 0;
    installAuthRouter({
      login: () => loginResponse.promise,
      me: () => {
        meRequests += 1;
        if (meRequests === 1) return jsonResponse(userA);
        if (meRequests === 2) return signalMe.promise;
        if (meRequests === 3) return confirmMe.promise;
        return jsonResponse(userA);
      },
    });
    const store = useAuthStore();
    const channel = FakeBroadcastChannel.instances[0];
    const loginPromise = store.loginWithPassword({ username: "alice", password: "Passw0rd!x" });
    try {
      channel.receive(null);
      await vi.waitFor(() => expect(meRequests).toBe(1));
      await vi.waitFor(() => expect(store.currentUser?.id).toBe("u-alice"));
      channel.receive(null);
      await vi.waitFor(() => expect(meRequests).toBe(2));
      await flushMicrotasks();
      loginResponse.resolve(jsonResponse({ user: userA, session: sessionInfo }));
      await vi.waitFor(() => expect(meRequests).toBe(3));

      await expect(withTimeout(store.logout(), "logout")).resolves.toBeUndefined();
      expect(store.currentUser).toBeNull();
      expect(localStorage.getItem(USER_PREVIEW_CACHE_KEY)).toBeNull();

      confirmMe.resolve(jsonResponse(userA));
      await flushMicrotasks();
      signalMe.resolve(jsonResponse(userA));
      await flushMicrotasks();

      const outcome = await withTimeout(
        loginPromise.then(
          (user) => ({ status: "resolved" as const, user }),
          (error: unknown) => ({ status: "rejected" as const, error }),
        ),
        "initial login",
      );
      expect(outcome.status).toBe("rejected");
      expect(store.currentUser).toBeNull();
      expect(localStorage.getItem(USER_PREVIEW_CACHE_KEY)).toBeNull();
    } finally {
      confirmMe.resolve(jsonResponse(userA));
      signalMe.resolve(jsonResponse(userA));
      await flushMicrotasks();
      vi.unstubAllGlobals();
    }
  });
});
