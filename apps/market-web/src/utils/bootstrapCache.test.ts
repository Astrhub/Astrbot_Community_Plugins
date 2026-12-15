// @vitest-environment jsdom

import { afterEach, beforeEach, describe, expect, it, vi } from "vite-plus/test";
import {
  SITE_CONFIG_CACHE_KEY,
  USER_PREVIEW_CACHE_KEY,
  USER_PREVIEW_MAX_AGE_MS,
  clearUserPreviewEntry,
  readCachedSiteConfig,
  readCachedUserPreview,
  writeCachedSiteConfig,
  writeUserPreviewEntry,
} from "./bootstrapCache";

describe("bootstrap cache", () => {
  beforeEach(() => {
    localStorage.clear();
    vi.restoreAllMocks();
  });

  it("persists public site configuration for synchronous bootstrap", () => {
    const config = {
      name: "Cached Market",
      icon_url: "/logo.webp",
      web_url: "https://plugins.example.com",
      subtitle: "subtitle",
      description: "description",
      contact_email: "",
      docs_url: "https://docs.example.com",
      auth: {
        github_login_enabled: true,
        public_login_enabled: true,
        email_registration_enabled: false,
        email_verification_required: true,
        login_agreement_enabled: false,
        login_agreement_text: "",
        service_terms_enabled: false,
        service_terms_text: "",
        terms_revision: "",
      },
      market: {
        submissions_enabled: true,
        comments_enabled: true,
        likes_enabled: true,
        max_plugin_tags: 8,
      },
    };

    writeCachedSiteConfig(config);

    expect(readCachedSiteConfig()).toEqual(config);
    expect(JSON.parse(localStorage.getItem(SITE_CONFIG_CACHE_KEY) || "{}").version).toBe(1);
  });

  it("stores only display-safe user fields and clears them explicitly", () => {
    writeUserPreviewEntry({
      id: "user-1",
      role: "core_admin",
      github_login: "reviewer",
      avatar_url: "https://example.com/avatar.png",
      access_token: "must-not-be-cached",
    });

    const raw = localStorage.getItem(USER_PREVIEW_CACHE_KEY) || "";
    expect(readCachedUserPreview()).toEqual({
      github_login: "reviewer",
      avatar_url: "https://example.com/avatar.png",
    });
    expect(raw).not.toContain("core_admin");
    expect(raw).not.toContain("must-not-be-cached");

    clearUserPreviewEntry();
    expect(readCachedUserPreview()).toBeNull();
  });

  it("expires stale user previews", () => {
    vi.spyOn(Date, "now").mockReturnValue(USER_PREVIEW_MAX_AGE_MS + 10);
    localStorage.setItem(
      USER_PREVIEW_CACHE_KEY,
      JSON.stringify({
        version: 1,
        savedAt: 1,
        value: { github_login: "stale-user" },
      }),
    );

    expect(readCachedUserPreview()).toBeNull();
    expect(localStorage.getItem(USER_PREVIEW_CACHE_KEY)).toBeNull();
  });

  it("accepts legacy partial site cache and strips non-public fields", () => {
    localStorage.setItem(
      SITE_CONFIG_CACHE_KEY,
      JSON.stringify({
        version: 1,
        savedAt: Date.now(),
        value: {
          name: "Legacy Market",
          setup_required: true,
          auth: { github_login_enabled: true, oauth_credential_key_configured: true },
          contact_email: "ops@example.org",
        },
      }),
    );

    expect(readCachedSiteConfig()).toEqual({
      name: "Legacy Market",
      auth: { github_login_enabled: true },
      contact_email: "ops@example.org",
    });
    const stored = JSON.parse(localStorage.getItem(SITE_CONFIG_CACHE_KEY) || "{}");
    expect(stored.value.setup_required).toBeUndefined();
    expect(stored.value.auth.oauth_credential_key_configured).toBeUndefined();
  });

  it("clears only the corrupted cache key and keeps the other entry intact", () => {
    localStorage.setItem(
      SITE_CONFIG_CACHE_KEY,
      JSON.stringify({ version: 1, savedAt: Date.now(), value: { contact_email: 42 } }),
    );
    const preview = JSON.stringify({
      version: 1,
      savedAt: Date.now(),
      value: { github_login: "reviewer" },
    });
    localStorage.setItem(USER_PREVIEW_CACHE_KEY, preview);

    expect(readCachedSiteConfig()).toBeNull();
    expect(localStorage.getItem(SITE_CONFIG_CACHE_KEY)).toBeNull();
    expect(localStorage.getItem(USER_PREVIEW_CACHE_KEY)).toBe(preview);
  });

  it("does not rewrite cache when only JSON key order differs", () => {
    const savedAt = Date.now() - 1000;
    const preview = JSON.stringify({
      value: { avatar_url: "https://example.com/avatar.png", github_login: "reviewer" },
      savedAt,
      version: 1,
    });
    localStorage.setItem(USER_PREVIEW_CACHE_KEY, preview);

    expect(readCachedUserPreview()).toEqual({
      github_login: "reviewer",
      avatar_url: "https://example.com/avatar.png",
    });
    expect(localStorage.getItem(USER_PREVIEW_CACHE_KEY)).toBe(preview);
  });

  it("clears malformed envelopes and non-finite timestamps", () => {
    localStorage.setItem(SITE_CONFIG_CACHE_KEY, "{not-json");
    expect(readCachedSiteConfig()).toBeNull();
    expect(localStorage.getItem(SITE_CONFIG_CACHE_KEY)).toBeNull();

    localStorage.setItem(
      USER_PREVIEW_CACHE_KEY,
      '{"version":1,"savedAt":1e999,"value":{"github_login":"reviewer"}}',
    );
    expect(readCachedUserPreview()).toBeNull();
    expect(localStorage.getItem(USER_PREVIEW_CACHE_KEY)).toBeNull();
  });

  it("sanitizes cached user previews and rejects empty or wrong-typed previews", () => {
    const savedAt = Date.now();
    localStorage.setItem(
      USER_PREVIEW_CACHE_KEY,
      JSON.stringify({
        version: 1,
        savedAt,
        value: {
          github_login: "reviewer",
          role: "core_admin",
          access_token: "secret-token",
          permissions: ["admin"],
        },
      }),
    );

    expect(readCachedUserPreview()).toEqual({ github_login: "reviewer" });
    const sanitized = localStorage.getItem(USER_PREVIEW_CACHE_KEY) || "";
    expect(sanitized).not.toContain("core_admin");
    expect(sanitized).not.toContain("secret-token");
    expect(sanitized).not.toContain("permissions");
    expect(JSON.parse(sanitized).savedAt).toBe(savedAt);

    localStorage.setItem(
      USER_PREVIEW_CACHE_KEY,
      JSON.stringify({ version: 1, savedAt: Date.now(), value: { role: "core_admin" } }),
    );
    expect(readCachedUserPreview()).toBeNull();
    expect(localStorage.getItem(USER_PREVIEW_CACHE_KEY)).toBeNull();

    localStorage.setItem(
      USER_PREVIEW_CACHE_KEY,
      JSON.stringify({
        version: 1,
        savedAt: Date.now(),
        value: { github_login: 42, role: "core_admin" },
      }),
    );
    expect(readCachedUserPreview()).toBeNull();
    expect(localStorage.getItem(USER_PREVIEW_CACHE_KEY)).toBeNull();
  });

  it("does not persist an empty user preview", () => {
    expect(writeUserPreviewEntry({ id: "user-1", role: "core_admin" }).preview).toBeNull();
    expect(localStorage.getItem(USER_PREVIEW_CACHE_KEY)).toBeNull();
  });

  it("writes only whitelisted public site fields and legal empty strings", () => {
    const legacyInput = {
      name: "Market",
      contact_email: "",
      docs_url: "",
      setup_required: true,
      auth: {
        github_login_enabled: true,
        oauth_credential_key_configured: true,
      },
      market: { max_plugin_tags: 0 },
    };
    writeCachedSiteConfig(legacyInput);

    const raw = localStorage.getItem(SITE_CONFIG_CACHE_KEY) || "";
    expect(raw).not.toContain("setup_required");
    expect(raw).not.toContain("oauth_credential_key_configured");
    expect(readCachedSiteConfig()).toEqual({
      name: "Market",
      contact_email: "",
      docs_url: "",
      auth: { github_login_enabled: true },
      market: { max_plugin_tags: 0 },
    });
  });

  it("keeps loading when storage reads or writes throw", () => {
    const getItem = vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
      throw new Error("storage disabled");
    });
    expect(readCachedSiteConfig()).toBeNull();
    expect(readCachedUserPreview()).toBeNull();
    getItem.mockRestore();

    const setItem = vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new Error("quota exceeded");
    });
    expect(() => writeCachedSiteConfig({ name: "Market" })).not.toThrow();
    expect(() => writeUserPreviewEntry({ id: "user-1", github_login: "reviewer" })).not.toThrow();
    setItem.mockRestore();
  });

  const cacheEnvelope = (value: unknown, savedAt = Date.now()): string =>
    JSON.stringify({ version: 1, savedAt, value });

  it.each([
    {
      name: "user preview account switch while sanitizing",
      key: USER_PREVIEW_CACHE_KEY,
      before: cacheEnvelope({ github_login: "old-user", role: "core_admin" }),
      next: cacheEnvelope({ github_login: "new-user" }),
      read: readCachedUserPreview,
    },
    {
      name: "logout while sanitizing user preview",
      key: USER_PREVIEW_CACHE_KEY,
      before: cacheEnvelope({ github_login: "old-user", role: "core_admin" }),
      next: null,
      read: readCachedUserPreview,
    },
    {
      name: "fresh user preview replacing an expired entry",
      key: USER_PREVIEW_CACHE_KEY,
      before: cacheEnvelope(
        { github_login: "expired-user" },
        Date.now() - USER_PREVIEW_MAX_AGE_MS - 1000,
      ),
      next: cacheEnvelope({ github_login: "fresh-user" }),
      read: readCachedUserPreview,
    },
    {
      name: "fresh user preview replacing malformed JSON",
      key: USER_PREVIEW_CACHE_KEY,
      before: "{not-json",
      next: cacheEnvelope({ github_login: "fresh-user" }),
      read: readCachedUserPreview,
    },
    {
      name: "updated site config while sanitizing",
      key: SITE_CONFIG_CACHE_KEY,
      before: cacheEnvelope({ name: "Old Market", setup_required: true }),
      next: cacheEnvelope({ name: "New Market" }),
      read: readCachedSiteConfig,
    },
    {
      name: "updated site config replacing invalid data",
      key: SITE_CONFIG_CACHE_KEY,
      before: cacheEnvelope({ name: false }),
      next: cacheEnvelope({ name: "New Market" }),
      read: readCachedSiteConfig,
    },
  ])("keeps newer storage data during read-time cleanup: $name", ({ key, before, next, read }) => {
    localStorage.setItem(key, before);
    vi.spyOn(Storage.prototype, "getItem").mockImplementationOnce(() => {
      if (next === null) {
        localStorage.removeItem(key);
      } else {
        localStorage.setItem(key, next);
      }
      return before;
    });

    expect(read()).toBeNull();
    expect(localStorage.getItem(key)).toBe(next);
  });

  it.each([
    {
      name: "keeping the sanitized value without writing when the cleanup check throws",
      key: USER_PREVIEW_CACHE_KEY,
      before: cacheEnvelope({ github_login: "old-user", role: "core_admin" }),
      expected: { github_login: "old-user" },
      read: readCachedUserPreview,
    },
    {
      name: "skipping deletion of an expired entry when the cleanup check throws",
      key: USER_PREVIEW_CACHE_KEY,
      before: cacheEnvelope(
        { github_login: "stale-user" },
        Date.now() - USER_PREVIEW_MAX_AGE_MS - 1000,
      ),
      expected: null,
      read: readCachedUserPreview,
    },
  ])("$name", ({ key, before, expected, read }) => {
    localStorage.setItem(key, before);
    vi.spyOn(Storage.prototype, "getItem")
      .mockReturnValueOnce(before)
      .mockImplementationOnce(() => {
        throw new Error("storage read failed");
      });
    const setItem = vi.spyOn(Storage.prototype, "setItem");
    const removeItem = vi.spyOn(Storage.prototype, "removeItem");

    expect(read()).toEqual(expected);
    expect(localStorage.getItem(key)).toBe(before);
    expect(setItem).not.toHaveBeenCalled();
    expect(removeItem).not.toHaveBeenCalled();
  });

  it.each([
    {
      name: "site config",
      key: SITE_CONFIG_CACHE_KEY,
      raw: cacheEnvelope({ name: "Market" }),
      expected: { name: "Market" },
      read: readCachedSiteConfig,
    },
    {
      name: "user preview",
      key: USER_PREVIEW_CACHE_KEY,
      raw: cacheEnvelope({ github_login: "reviewer" }),
      expected: { github_login: "reviewer" },
      read: readCachedUserPreview,
    },
  ])("reads a clean $name cache once without rewriting it", ({ key, raw, expected, read }) => {
    localStorage.setItem(key, raw);
    const getItem = vi.spyOn(Storage.prototype, "getItem");
    const setItem = vi.spyOn(Storage.prototype, "setItem");

    expect(read()).toEqual(expected);
    expect(getItem).toHaveBeenCalledTimes(1);
    expect(setItem).not.toHaveBeenCalled();
    expect(localStorage.getItem(key)).toBe(raw);
  });
});

describe("storage locks and preview refresh", () => {
  beforeEach(() => {
    localStorage.clear();
    vi.restoreAllMocks();
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.useRealTimers();
  });

  it("reports changed true when writing changes the preview cache", async () => {
    const result = writeUserPreviewEntry({ id: "u-1", username: "alice" });
    expect(result.preview).toEqual({ username: "alice" });
    expect(result.changed).toBe(true);
    await expect(result.promise).resolves.toBe(true);
  });

  it("reports changed false when the same preview is written within a day", async () => {
    const user = { id: "u-1", username: "alice" };
    const first = writeUserPreviewEntry(user);
    const second = writeUserPreviewEntry(user);
    expect(first.changed).toBe(true);
    expect(second.changed).toBe(false);
    await expect(second.promise).resolves.toBe(false);
  });

  it("reports changed false when clearing an absent preview key", async () => {
    const result = clearUserPreviewEntry();
    expect(result.preview).toBeNull();
    expect(result.changed).toBe(false);
    await expect(result.promise).resolves.toBe(false);
  });

  it("skips rewriting the user preview when the value is unchanged", () => {
    const setItem = vi.spyOn(Storage.prototype, "setItem");
    const user = { id: "u-1", username: "alice" };
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-01-01T00:00:00Z"));
    writeUserPreviewEntry(user);
    const first = localStorage.getItem(USER_PREVIEW_CACHE_KEY);

    vi.setSystemTime(new Date("2026-01-01T00:01:00Z"));
    writeUserPreviewEntry(user);

    expect(setItem).toHaveBeenCalledTimes(1);
    expect(first).not.toBeNull();
    expect(localStorage.getItem(USER_PREVIEW_CACHE_KEY)).toBe(first);
  });

  it("keeps undefined keys out of the stored preview and rewrites only on real changes", () => {
    const setItem = vi.spyOn(Storage.prototype, "setItem");
    const partialUser = { id: "u-1", github_login: "alice" };
    const realShapeUser = {
      id: "u-2",
      internal_username: "smoke_user",
      public_username: "smoke_user",
      avatar_url: "",
      effective_avatar_url: "",
      avatar_backend: "oauth" as const,
    };
    const storedValue = () =>
      JSON.parse(localStorage.getItem(USER_PREVIEW_CACHE_KEY) || "{}").value as Record<
        string,
        unknown
      >;
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-01-01T00:00:00Z"));

    writeUserPreviewEntry(partialUser);
    expect(storedValue()).toEqual({ github_login: "alice" });
    expect(Object.keys(readCachedUserPreview() || {})).toEqual(["github_login"]);

    writeUserPreviewEntry(realShapeUser);
    expect(storedValue()).toEqual({
      internal_username: "smoke_user",
      public_username: "smoke_user",
      avatar_backend: "oauth",
    });
    expect(Object.keys(readCachedUserPreview() || {}).sort()).toEqual(
      Object.keys(storedValue()).sort(),
    );

    vi.setSystemTime(new Date("2026-01-01T00:01:00Z"));
    writeUserPreviewEntry(realShapeUser);
    expect(setItem).toHaveBeenCalledTimes(2);

    writeUserPreviewEntry({ ...realShapeUser, public_username: "renamed" });
    expect(setItem).toHaveBeenCalledTimes(3);
    expect(storedValue()).toEqual({
      internal_username: "smoke_user",
      public_username: "renamed",
      avatar_backend: "oauth",
    });
  });

  it("refreshes savedAt when the cached preview is older than a day", () => {
    const user = { id: "u-1", username: "alice" };
    vi.useFakeTimers();
    try {
      vi.setSystemTime(new Date("2026-01-01T00:00:00Z"));
      writeUserPreviewEntry(user);
      const firstSavedAt = JSON.parse(localStorage.getItem(USER_PREVIEW_CACHE_KEY) || "{}").savedAt;

      vi.setSystemTime(new Date("2026-01-03T00:00:00Z"));
      writeUserPreviewEntry(user);
      const refreshed = JSON.parse(localStorage.getItem(USER_PREVIEW_CACHE_KEY) || "{}");

      expect(refreshed.savedAt).toBe(Date.now());
      expect(refreshed.savedAt).not.toBe(firstSavedAt);
    } finally {
      vi.useRealTimers();
    }
  });

  it("runs cache cleanup inside the named lock when Web Locks is available", () => {
    const request = vi.fn((_name: string, task: () => void) => Promise.resolve(task()));
    vi.stubGlobal(
      "navigator",
      Object.create(navigator, { locks: { value: { request }, configurable: true } }),
    );
    localStorage.setItem(USER_PREVIEW_CACHE_KEY, "{not-json");

    expect(readCachedUserPreview()).toBeNull();
    expect(request).toHaveBeenCalledWith(USER_PREVIEW_CACHE_KEY, expect.any(Function));
    expect(localStorage.getItem(USER_PREVIEW_CACHE_KEY)).toBeNull();
  });

  it("defers cache cleanup to the lock callback", async () => {
    const request = vi.fn(
      (_name: string, task: () => void) =>
        new Promise<void>((resolve) => setTimeout(() => resolve(task()), 0)),
    );
    vi.stubGlobal(
      "navigator",
      Object.create(navigator, { locks: { value: { request }, configurable: true } }),
    );
    localStorage.setItem(USER_PREVIEW_CACHE_KEY, "{not-json");

    expect(readCachedUserPreview()).toBeNull();
    expect(localStorage.getItem(USER_PREVIEW_CACHE_KEY)).toBe("{not-json");
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(localStorage.getItem(USER_PREVIEW_CACHE_KEY)).toBeNull();
  });
});
