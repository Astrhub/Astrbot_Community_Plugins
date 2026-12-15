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
export const USER_PREVIEW_REFRESH_AFTER_MS = USER_PREVIEW_MAX_AGE_MS / 7;

export type { UserPreview };

function getStorage(): Storage | null {
  try {
    return typeof localStorage === "undefined" ? null : localStorage;
  } catch {
    return null;
  }
}

// Web Locks serializes cache cleanup and writes across same-origin tabs; without it, the
// synchronous compare-then-write fallback is not atomic.
function runWithStorageLock(key: string, task: () => void): void {
  const locks = typeof navigator === "undefined" ? undefined : navigator.locks;
  if (locks) {
    void locks.request(key, task).catch(() => undefined);
    return;
  }
  task();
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
    runWithStorageLock(key, () => removeStoredKeyIfUnchanged(storage, key, raw));
    return null;
  }

  const envelope = parseCacheEnvelope(parsedJson);
  if (!envelope) {
    runWithStorageLock(key, () => removeStoredKeyIfUnchanged(storage, key, raw));
    return null;
  }
  if (maxAgeMs && Date.now() - envelope.savedAt > maxAgeMs) {
    runWithStorageLock(key, () => removeStoredKeyIfUnchanged(storage, key, raw));
    return null;
  }

  const value = parseValue(envelope.value);
  if (value === null) {
    runWithStorageLock(key, () => removeStoredKeyIfUnchanged(storage, key, raw));
    return null;
  }
  if (!jsonValuesEqual(envelope.value, value)) {
    const state = storedValueState(storage, key, raw);
    if (state === "changed") return null;
    if (state === "unreadable") return value;
    runWithStorageLock(key, () => {
      if (storedValueState(storage, key, raw) !== "same") return;
      try {
        storage.setItem(
          key,
          JSON.stringify({ version: CACHE_VERSION, savedAt: envelope.savedAt, value }),
        );
      } catch {
        // Storage may be unavailable or full; the sanitized value is still returned.
      }
    });
  }
  return value;
}

function writeEnvelope<T>(key: string, value: T, refreshAfterMs?: number): void {
  runWithStorageLock(key, () => {
    const storage = getStorage();
    if (!storage) return;
    const now = Date.now();
    let existingRaw: string | null = null;
    try {
      existingRaw = storage.getItem(key);
    } catch {
      // Storage may be unavailable; attempt the write with the entry treated as absent.
    }
    if (existingRaw) {
      let parsed: unknown = null;
      try {
        parsed = JSON.parse(existingRaw);
      } catch {
        // Corrupted entries are replaced below.
      }
      const existing = parseCacheEnvelope(parsed);
      if (
        existing &&
        jsonValuesEqual(existing.value, value) &&
        (refreshAfterMs === undefined || now - existing.savedAt < refreshAfterMs)
      ) {
        return;
      }
    }
    try {
      storage.setItem(key, JSON.stringify({ version: CACHE_VERSION, savedAt: Date.now(), value }));
    } catch {
      // Storage may be unavailable or full; network data remains the source of truth.
    }
  });
}

function optionalText(value: unknown): string | undefined {
  const text = typeof value === "string" ? value.trim() : "";
  return text || undefined;
}

// JSON storage drops keys whose value is undefined, so drop them before parsing to keep the
// compared preview and the stored value in the same shape.
function compactPreview(preview: UserPreview): UserPreview {
  return Object.fromEntries(
    Object.entries(preview).filter(([, value]) => value !== undefined),
  ) as UserPreview;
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

function buildUserPreview(user: User): UserPreview | null {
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
  return parseUserPreview(compactPreview(preview));
}

export interface UserPreviewCacheEntry {
  preview: UserPreview | null;
  changed: boolean | null;
  promise: Promise<boolean>;
}

function readStoredRaw(storage: Storage, key: string): { readable: boolean; raw: string | null } {
  try {
    return { readable: true, raw: storage.getItem(key) };
  } catch {
    return { readable: false, raw: null };
  }
}

function updateUserPreviewCache(preview: UserPreview | null): boolean {
  const storage = getStorage();
  if (!storage) return false;
  const before = readStoredRaw(storage, USER_PREVIEW_CACHE_KEY);
  if (!before.readable) return false;

  if (preview === null) {
    if (before.raw === null) return false;
    try {
      storage.removeItem(USER_PREVIEW_CACHE_KEY);
    } catch {
      return false;
    }
  } else {
    const now = Date.now();
    if (before.raw) {
      let parsed: unknown = null;
      try {
        parsed = JSON.parse(before.raw);
      } catch {
        // Corrupted entries are replaced below.
      }
      const existing = parseCacheEnvelope(parsed);
      if (
        existing &&
        jsonValuesEqual(existing.value, preview) &&
        now - existing.savedAt < USER_PREVIEW_REFRESH_AFTER_MS
      ) {
        return false;
      }
    }
    try {
      storage.setItem(
        USER_PREVIEW_CACHE_KEY,
        JSON.stringify({ version: CACHE_VERSION, savedAt: Date.now(), value: preview }),
      );
    } catch {
      return false;
    }
  }

  const after = readStoredRaw(storage, USER_PREVIEW_CACHE_KEY);
  return before.readable && after.readable && before.raw !== after.raw;
}

function runUserPreviewCacheTask(
  task: () => boolean,
): Pick<UserPreviewCacheEntry, "changed" | "promise"> {
  const locks = typeof navigator === "undefined" ? undefined : navigator.locks;
  if (!locks || typeof locks.request !== "function") {
    const changed = task();
    return { changed, promise: Promise.resolve(changed) };
  }
  let requested: Promise<boolean>;
  try {
    requested = Promise.resolve(locks.request(USER_PREVIEW_CACHE_KEY, task));
  } catch {
    return { changed: null, promise: Promise.resolve(false) };
  }
  const promise = requested.then((changed) => changed === true).catch(() => false);
  return { changed: null, promise };
}

export function writeUserPreviewEntry(user: User): UserPreviewCacheEntry {
  const preview = buildUserPreview(user);
  return { preview, ...runUserPreviewCacheTask(() => updateUserPreviewCache(preview)) };
}

export function clearUserPreviewEntry(): UserPreviewCacheEntry {
  return { preview: null, ...runUserPreviewCacheTask(() => updateUserPreviewCache(null)) };
}

export function isUserPreviewStorageEvent(event: StorageEvent): boolean {
  if (event.key !== USER_PREVIEW_CACHE_KEY && event.key !== null) return false;
  try {
    return event.storageArea === localStorage;
  } catch {
    return false;
  }
}
