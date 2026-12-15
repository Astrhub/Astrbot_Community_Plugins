import type { User } from "@/types";
import {
  CACHE_VERSION,
  parseCacheEnvelope,
  parseUserPreview,
  type UserPreview,
} from "@/schemas/bootstrapCache";
import { parseSiteConfig, type SiteConfigPatch } from "@/schemas/site";

export const SITE_CONFIG_CACHE_KEY = "astrhub_site_config_v1";
export const USER_PREVIEW_CACHE_KEY = "astrhub_user_preview_v1";
export const USER_PREVIEW_MAX_AGE_MS = 7 * 24 * 60 * 60 * 1000;

export type { UserPreview };

function getStorage(): Storage | null {
  try {
    return typeof localStorage === "undefined" ? null : localStorage;
  } catch {
    return null;
  }
}

type StoredValueState = "same" | "changed" | "unreadable";

function storedValueState(storage: Storage, key: string, raw: string): StoredValueState {
  try {
    return storage.getItem(key) === raw ? "same" : "changed";
  } catch {
    return "unreadable";
  }
}

function removeStoredKey(storage: Storage, key: string): void {
  try {
    storage.removeItem(key);
  } catch {
    // Storage may be unavailable; memory state remains usable.
  }
}

function removeStoredKeyIfUnchanged(storage: Storage, key: string, raw: string): void {
  if (storedValueState(storage, key, raw) === "same") {
    removeStoredKey(storage, key);
  }
}

function jsonValuesEqual(left: unknown, right: unknown): boolean {
  if (left === right) return true;
  if (Array.isArray(left) || Array.isArray(right)) {
    return (
      Array.isArray(left) &&
      Array.isArray(right) &&
      left.length === right.length &&
      left.every((item, index) => jsonValuesEqual(item, right[index]))
    );
  }
  if (!left || !right || typeof left !== "object" || typeof right !== "object") return false;
  const leftRecord = left as Record<string, unknown>;
  const rightRecord = right as Record<string, unknown>;
  const leftKeys = Object.keys(leftRecord);
  const rightKeys = Object.keys(rightRecord);
  return (
    leftKeys.length === rightKeys.length &&
    leftKeys.every(
      (key) =>
        Object.prototype.hasOwnProperty.call(rightRecord, key) &&
        jsonValuesEqual(leftRecord[key], rightRecord[key]),
    )
  );
}

function readEnvelope<T>(
  key: string,
  parseValue: (value: unknown) => T | null,
  maxAgeMs?: number,
): T | null {
  const storage = getStorage();
  if (!storage) return null;
  let raw: string | null;
  try {
    raw = storage.getItem(key);
  } catch {
    return null;
  }
  if (!raw) return null;

  let parsedJson: unknown;
  try {
    parsedJson = JSON.parse(raw);
  } catch {
    removeStoredKeyIfUnchanged(storage, key, raw);
    return null;
  }

  const envelope = parseCacheEnvelope(parsedJson);
  if (!envelope) {
    removeStoredKeyIfUnchanged(storage, key, raw);
    return null;
  }
  if (maxAgeMs && Date.now() - envelope.savedAt > maxAgeMs) {
    removeStoredKeyIfUnchanged(storage, key, raw);
    return null;
  }

  const value = parseValue(envelope.value);
  if (value === null) {
    removeStoredKeyIfUnchanged(storage, key, raw);
    return null;
  }
  if (!jsonValuesEqual(envelope.value, value)) {
    const state = storedValueState(storage, key, raw);
    if (state === "changed") return null;
    if (state === "unreadable") return value;
    try {
      storage.setItem(
        key,
        JSON.stringify({ version: CACHE_VERSION, savedAt: envelope.savedAt, value }),
      );
    } catch {
      // Storage may be unavailable or full; the sanitized value is still returned.
    }
  }
  return value;
}

function writeEnvelope<T>(key: string, value: T): void {
  const storage = getStorage();
  if (!storage) return;
  try {
    storage.setItem(key, JSON.stringify({ version: CACHE_VERSION, savedAt: Date.now(), value }));
  } catch {
    // Storage may be unavailable or full; network data remains the source of truth.
  }
}

function optionalText(value: unknown): string | undefined {
  const text = typeof value === "string" ? value.trim() : "";
  return text || undefined;
}

export function readCachedSiteConfig(): SiteConfigPatch | null {
  return readEnvelope(SITE_CONFIG_CACHE_KEY, parseSiteConfig);
}

export function writeCachedSiteConfig(config: SiteConfigPatch): void {
  const sanitized = parseSiteConfig(config);
  if (!sanitized) return;
  writeEnvelope(SITE_CONFIG_CACHE_KEY, sanitized);
}

export function readCachedUserPreview(): UserPreview | null {
  return readEnvelope(USER_PREVIEW_CACHE_KEY, parseUserPreview, USER_PREVIEW_MAX_AGE_MS);
}

export function writeCachedUserPreview(user: User): UserPreview | null {
  const preview: UserPreview = {
    username: optionalText(user.username),
    public_username: optionalText(user.public_username),
    internal_username: optionalText(user.internal_username),
    github_login: optionalText(user.github_login),
    login: optionalText(user.login),
    avatar: optionalText(user.avatar),
    avatar_url: optionalText(user.avatar_url),
    effective_avatar_url: optionalText(user.effective_avatar_url),
    avatar_backend:
      user.avatar_backend === "uploaded" || user.avatar_backend === "oauth"
        ? user.avatar_backend
        : undefined,
  };
  const parsed = parseUserPreview(preview);
  if (!parsed) {
    clearCachedUserPreview();
    return null;
  }
  writeEnvelope(USER_PREVIEW_CACHE_KEY, parsed);
  return parsed;
}

export function clearCachedUserPreview(): void {
  const storage = getStorage();
  if (!storage) return;
  removeStoredKey(storage, USER_PREVIEW_CACHE_KEY);
}
