import { describe, expect, expectTypeOf, it } from "vite-plus/test";
import type { OAuthIdentity, User, UserSession } from "@/types";
import {
  parseAvatarResponse,
  parseEmailChangeRequestResponse,
  parseEmailChangeVerifyResponse,
  parseLoginResponse,
  parseOAuthIdentitiesResponse,
  parsePasswordChangeResponse,
  parsePasswordResetVerifyResponse,
  parseRevokeOthersResponse,
  parseSessionListResponse,
  parseSessionRevokeResponse,
  parseUnbindOAuthResponse,
  parseUser,
} from "./user";

const oauthIdentity = {
  id: "oauth-1",
  provider: "github",
  instance_url: "https://github.com",
  provider_user_id: "12345",
  provider_login: "piexian",
  provider_email: "piexian@example.com",
  avatar_url: "https://avatars.example.com/1",
  profile_url: "https://github.com/piexian",
  rotation_status: "active",
  expires_at: null,
  token_refreshed_at: "2026-01-01T00:00:00Z",
  created_at: "2025-12-01T00:00:00Z",
  updated_at: "2026-01-01T00:00:00Z",
};

const session = {
  id: "session-1",
  trusted: true,
  device_label: "Chrome on Linux",
  ip_address: "203.0.113.10",
  created_at: "2026-01-01T00:00:00Z",
  last_seen_at: "2026-01-02T00:00:00Z",
  expires_at: "2026-02-01T00:00:00Z",
  is_current: true,
};

const fullUser = {
  id: "u-1",
  public_username: "piexian",
  internal_username: "piexian",
  github_login: "piexian",
  github_name: "Piexian",
  bio: "market maintainer",
  auth_source: "github",
  role: "admin",
  account_tier: "developer",
  is_developer: true,
  has_oauth_binding: true,
  has_github_app_installation: false,
  can_submit_plugin: true,
  can_submit_zip_plugin: true,
  has_delegated_plugins: false,
  has_active_plugins: true,
  has_password: true,
  oauth_identities: [oauthIdentity, { ...oauthIdentity, id: "oauth-2", provider: "gitlab" }],
  oauth_providers: ["github", "gitlab"],
  email: "piexian@example.com",
  email_verified: true,
  email_verified_at: null,
  avatar_url: "https://avatars.example.com/1",
  effective_avatar_url: "https://avatars.example.com/1",
  avatar_backend: "oauth",
  uploaded_avatar_url: "https://cdn.example.com/avatar.webp",
  muted_until: null,
  muted_by: null,
  muted_reason: null,
  github_email: "piexian@example.com",
  notification_email: "notify@example.com",
  notify_plugin_review: true,
  notify_comments: true,
  notify_replies: false,
  notify_likes: true,
  notify_unlist: false,
  email_notify_plugin_review: true,
  email_notify_pending_review: true,
  email_notify_comments: false,
  email_notify_replies: true,
  email_notify_likes: false,
  email_notify_unlist: true,
  created_at: "2025-11-01T00:00:00Z",
  updated_at: "2026-01-01T00:00:00Z",
  github_refresh_interval_seconds: 3600,
};

describe("user schemas", () => {
  it("parses a complete user, preserves unknown fields and stays assignable to User", () => {
    const parsed = parseUser(fullUser);
    if (!parsed) throw new Error("expected user to parse");
    expect(parsed).toEqual(fullUser);
    expect(parsed.github_refresh_interval_seconds).toBe(3600);
    expect(parsed.oauth_identities).toHaveLength(2);
    const compatible: User = parsed;
    expect(compatible.id).toBe("u-1");
  });

  it("keeps ZIP submission permission independent from Git repository permission", () => {
    expect(
      parseUser({ ...fullUser, can_submit_plugin: false, can_submit_zip_plugin: true })
        ?.can_submit_zip_plugin,
    ).toBe(true);
    expect(
      parseUser({ ...fullUser, can_submit_plugin: true, can_submit_zip_plugin: false })
        ?.can_submit_zip_plugin,
    ).toBe(false);
  });
  it("exposes User, UserSession and OAuthIdentity as the exact schema output types", () => {
    const parsed = parseUser(fullUser);
    if (!parsed) throw new Error("expected user to parse");
    expectTypeOf(parsed).toEqualTypeOf<User>();

    const sessions = parseSessionListResponse({ items: [session] });
    if (!sessions) throw new Error("expected sessions to parse");
    expectTypeOf(sessions.items).toEqualTypeOf<UserSession[]>();

    const identities = parseOAuthIdentitiesResponse({ items: [oauthIdentity] });
    if (!identities) throw new Error("expected identities to parse");
    expectTypeOf(identities.items).toEqualTypeOf<OAuthIdentity[]>();
  });

  it("requires a non-empty string or positive integer user id", () => {
    const withoutId: Record<string, unknown> = { ...fullUser };
    delete withoutId.id;
    expect(parseUser(withoutId)).toBeNull();
    expect(parseUser({ ...fullUser, id: "" })).toBeNull();
    expect(parseUser({ ...fullUser, id: 0 })).toBeNull();
    expect(parseUser({ ...fullUser, id: -1 })).toBeNull();
    expect(parseUser({ ...fullUser, id: 42 })?.id).toBe(42);
    expect(parseUser({ ...fullUser, id: "u-1" })?.id).toBe("u-1");
  });

  it("rejects invalid roles, tiers, avatar backends and boolean strings", () => {
    expect(parseUser({ ...fullUser, role: "superuser" })).toBeNull();
    expect(parseUser({ ...fullUser, account_tier: "vip" })).toBeNull();
    expect(parseUser({ ...fullUser, avatar_backend: "gravatar" })).toBeNull();
    expect(parseUser({ ...fullUser, can_submit_plugin: "true" })).toBeNull();
  });

  it("accepts nullable moderation and email verification fields", () => {
    const parsed = parseUser({
      ...fullUser,
      muted_until: null,
      email_verified_at: null,
      muted_by: null,
    });
    expect(parsed?.muted_until).toBeNull();
    expect(parsed?.email_verified_at).toBeNull();
    expect(parsed?.muted_by).toBeNull();
  });

  it("validates nested OAuth identities and nullable timestamps", () => {
    expect(parseUser({ ...fullUser, oauth_identities: [{ ...oauthIdentity, id: 7 }] })).toBeNull();
    const parsed = parseUser({
      ...fullUser,
      oauth_identities: [
        { ...oauthIdentity, expires_at: null, created_at: null, updated_at: null },
      ],
    });
    expect(parsed?.oauth_identities?.[0]?.expires_at).toBeNull();
    expect(parsed?.oauth_identities?.[0]?.created_at).toBeNull();
    expect(parsed?.oauth_identities?.[0]?.updated_at).toBeNull();
  });

  it("parses login responses with user and session", () => {
    const parsed = parseLoginResponse({ user: fullUser, session });
    expect(parsed?.user.id).toBe("u-1");
    expect(parsed?.session).toEqual(session);
    expect(parseLoginResponse({})).toBeNull();
    expect(parseLoginResponse({ user: {} })).toBeNull();
    expect(parseLoginResponse({ user: "x" })).toBeNull();
    expect(
      parseLoginResponse({ user: fullUser, session: { id: "s", is_current: "yes" } }),
    ).toBeNull();
  });

  it("distinguishes completed and verification pending email change responses", () => {
    const completed = parseEmailChangeRequestResponse({
      accepted: true,
      completed: true,
      verification_required: false,
      user: fullUser,
    });
    const pending = parseEmailChangeRequestResponse({
      accepted: true,
      completed: false,
      verification_required: true,
      change_id: "change-1",
      expires_in: 600,
    });
    expect(completed?.completed).toBe(true);
    expect(pending?.completed).toBe(false);
    if (!completed || completed.completed !== true) throw new Error("expected completed response");
    expect(completed.user.id).toBe("u-1");
    if (!pending || pending.completed !== false) throw new Error("expected pending response");
    expect(pending.change_id).toBe("change-1");
    expect(pending.expires_in).toBe(600);
    expect(
      parseEmailChangeRequestResponse({ completed: true, verification_required: true }),
    ).toBeNull();
  });

  it("requires boolean session revocation flags", () => {
    expect(parseSessionRevokeResponse({ revoked: true, is_current: "false" })).toBeNull();
    expect(parseSessionRevokeResponse({ revoked: true, is_current: false })).toEqual({
      revoked: true,
      is_current: false,
    });
  });

  it("accepts only the password reset verification shape", () => {
    expect(parsePasswordResetVerifyResponse({ reset: true })).toEqual({ reset: true });
    expect(parsePasswordResetVerifyResponse({ ok: true })).toBeNull();
  });

  it("validates session lists and rejects malformed session entries", () => {
    expect(parseSessionListResponse({ items: [session] })).toEqual({ items: [session] });
    expect(parseSessionListResponse({ items: [{ ...session, created_at: null }] })).toBeNull();
    expect(parseSessionListResponse({ items: [{ ...session, id: "" }] })).toBeNull();
    expect(parseSessionListResponse({ items: [{ ...session, is_current: "yes" }] })).toBeNull();
  });

  it("validates OAuth identity lists", () => {
    const response = { items: [oauthIdentity], has_password: true, can_unbind_any: false };
    expect(parseOAuthIdentitiesResponse(response)).toEqual(response);
    expect(parseOAuthIdentitiesResponse({ items: [{ ...oauthIdentity, id: 5 }] })).toBeNull();
    expect(parseOAuthIdentitiesResponse({})).toBeNull();
  });

  it("counts revoked sessions with non-negative integers", () => {
    expect(parseRevokeOthersResponse({ revoked_count: 2 })).toEqual({ revoked_count: 2 });
    expect(parseRevokeOthersResponse({ revoked_count: -1 })).toBeNull();
    expect(parseRevokeOthersResponse({ revoked_count: "2" })).toBeNull();
  });

  it("parses remaining user mutation receipts", () => {
    expect(parsePasswordChangeResponse({ updated: true, user: fullUser })?.updated).toBe(true);
    expect(parseAvatarResponse({ user: fullUser })?.user.id).toBe("u-1");
    expect(parseUnbindOAuthResponse({ revoked: true, user: fullUser })?.revoked).toBe(true);
    expect(parseEmailChangeVerifyResponse({ changed: true, user: fullUser })?.changed).toBe(true);
    expect(parsePasswordChangeResponse({ updated: false, user: fullUser })).toBeNull();
    expect(parseAvatarResponse({ user: {} })).toBeNull();
  });
  it("accepts the real API shapes of /v1/me, sessions and OAuth identities", () => {
    const realMe = {
      id: "user_1",
      github_id: null,
      github_login: "",
      internal_username: "smoke_user",
      public_username: "smoke_user",
      email_verified_at: null,
      session_version: 1,
      auth_source: "email",
      github_name: "smoke_user",
      avatar_url: "",
      role: "user",
      muted_until: null,
      muted_reason: "",
      created_at: "2026-12-15T03:12:49.226028Z",
      updated_at: "2026-12-15T03:12:49.226061Z",
      uploaded_avatar_url: "",
      github_refresh_interval_seconds: 3600,
      notify_plugin_review: true,
      notify_comments: true,
      notify_replies: true,
      notify_likes: true,
      notify_unlist: true,
      email_notify_plugin_review: true,
      email_notify_pending_review: true,
      email_notify_comments: false,
      email_notify_replies: false,
      email_notify_likes: false,
      email_notify_unlist: true,
      bio: "",
      has_github_token: false,
      email_verified: false,
      has_password: true,
      effective_avatar_url: "",
      avatar_backend: "oauth",
      email: "smoke@example.com",
      github_email: "",
      notification_email: "",
      account_tier: "user",
      is_developer: false,
      has_oauth_binding: false,
      has_github_app_installation: false,
      has_active_plugins: false,
      oauth_identities: [],
      oauth_providers: [],
      can_submit_plugin: false,
      has_delegated_plugins: false,
    };
    const realSessions = {
      items: [
        {
          id: "sess_13dcfb7b0fdb4fe7bbbb053cade8e9d9",
          trusted: false,
          device_label: "API 客户端",
          ip_address: "127.0.0.1",
          created_at: "2026-12-15T03:13:00.707504Z",
          last_seen_at: "2026-12-15T03:13:00.726965Z",
          expires_at: "2026-12-22T03:13:00.707504Z",
          is_current: true,
        },
        {
          id: "sess_5dbf7e546dd848e6a5ed9f035720594b",
          trusted: false,
          device_label: "API 客户端",
          ip_address: "127.0.0.1",
          created_at: "2026-12-15T03:12:49.391128Z",
          last_seen_at: "2026-12-15T03:12:49.391128Z",
          expires_at: "2026-12-22T03:12:49.391128Z",
          is_current: false,
        },
      ],
    };
    const realOauthIdentities = { items: [], has_password: true, can_unbind_any: true };

    const me = parseUser(realMe);
    expect(me).not.toBeNull();
    expect(me?.id).toBe("user_1");
    expect(me?.github_id).toBeNull();
    expect(me?.session_version).toBe(1);
    const compatible: User = me!;
    expect(compatible.role).toBe("user");

    expect(parseSessionListResponse(realSessions)).toEqual(realSessions);

    const identities = parseOAuthIdentitiesResponse(realOauthIdentities);
    expect(identities?.items).toEqual([]);
    expect(identities?.has_password).toBe(true);
    expect(identities?.can_unbind_any).toBe(true);

    const login = parseLoginResponse({ user: realMe, session: realSessions.items[0] });
    expect(login?.user.public_username).toBe("smoke_user");
    expect(login?.session.is_current).toBe(true);
  });
});
