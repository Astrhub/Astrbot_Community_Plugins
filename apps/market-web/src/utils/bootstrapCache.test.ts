// @vitest-environment jsdom

import { beforeEach, describe, expect, it, vi } from "vite-plus/test";
import {
  SITE_CONFIG_CACHE_KEY,
  USER_PREVIEW_CACHE_KEY,
  USER_PREVIEW_MAX_AGE_MS,
  clearCachedUserPreview,
  readCachedSiteConfig,
  readCachedUserPreview,
  writeCachedSiteConfig,
  writeCachedUserPreview,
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
    writeCachedUserPreview({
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

    clearCachedUserPreview();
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
    expect(writeCachedUserPreview({ id: "user-1", role: "core_admin" })).toBeNull();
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
    expect(() => writeCachedUserPreview({ id: "user-1", github_login: "reviewer" })).not.toThrow();
    setItem.mockRestore();
  });
});
