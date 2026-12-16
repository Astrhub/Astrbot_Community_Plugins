import { describe, expect, it } from "vite-plus/test";
import {
  parseStorageBindingUpdateResponse,
  parseStorageProfileCreatePayload,
  parseStorageProfileListResponse,
} from "./storage";

const profile = {
  id: "local-fs-a",
  name: "本地目录 A",
  backend: "local",
  status: "active",
  config: { mode: "filesystem", root: "/tmp/a", public_base_url: "" },
  has_secret: false,
  legacy: true,
  health_status: "healthy",
  health_message: "",
  last_checked_at: "",
  created_by: "",
  updated_by: "",
  created_at: "",
  updated_at: "",
  bound_purposes: [],
  active_object_count: 0,
  pending_object_count: 0,
  has_active_migrations: false,
  capabilities: {},
};

describe("storage schemas", () => {
  it("accepts a profile with backend-specific config keys", () => {
    const parsed = parseStorageProfileListResponse({
      items: [{ ...profile, config: { ...profile.config, use_market_db: true } }],
    });

    expect(parsed?.items[0].config.use_market_db).toBe(true);
    expect(parsed?.items[0].last_checked_at).toBe("");
  });

  it("rejects a profile without has_secret", () => {
    expect(
      parseStorageProfileListResponse({ items: [{ ...profile, has_secret: undefined }] }),
    ).toBeNull();
    expect(parseStorageProfileListResponse({ items: "none" })).toBeNull();
  });

  it("accepts a binding receipt without a migration", () => {
    const receipt = {
      binding: { purpose: "avatar", profile_id: "", generation: 0, updated_by: "", updated_at: "" },
      migration: null,
    };

    expect(parseStorageBindingUpdateResponse(receipt)).toEqual(receipt);
  });

  it("rejects an empty profile id in the create payload", () => {
    expect(
      parseStorageProfileCreatePayload({
        id: "",
        name: "主存储",
        backend: "local",
        config: {},
        secret: {},
      }),
    ).toBeNull();
  });
});
