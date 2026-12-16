export const normalizeBaseUrl = (value: string | undefined): string =>
  String(value ?? "")
    .trim()
    .replace(/\/$/, "");

export const WINDOW_ORIGIN = typeof window !== "undefined" ? window.location.origin : "";
export const BASE_URL = normalizeBaseUrl(WINDOW_ORIGIN);
export const API_BASE_URL = normalizeBaseUrl(import.meta.env.VITE_API_BASE_URL);

export function apiErrorMessage(data: unknown, fallback: string): string {
  const payload = (data || {}) as Record<string, unknown>;
  for (const key of ["error", "detail", "message"]) {
    const value = payload[key];
    if (typeof value === "string" && value.trim()) return value;
    if (Array.isArray(value) && value.length) return JSON.stringify(value);
    if (value && typeof value === "object") return JSON.stringify(value);
  }
  return fallback;
}
