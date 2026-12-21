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

export function withRetryAfter(response: Response, message: string): string {
  if (response.status !== 503) return message;
  const seconds = response.headers.get("Retry-After");
  if (!seconds || !/^[1-9][0-9]*$/.test(seconds) || !Number.isSafeInteger(Number(seconds)))
    return message;
  return `${message}，请在 ${seconds} 秒后重试`;
}
