/// <reference types="node" />
import { randomUUID } from "node:crypto";
import { expect, request, test, type BrowserContext, type Page } from "@playwright/test";

test.use({ timezoneId: "Asia/Shanghai" });

const apiBaseUrl = process.env.VITE_API_BASE_URL || "";
if (!apiBaseUrl) throw new Error("VITE_API_BASE_URL is required for account E2E tests");
const previewKey = "astrhub_user_preview_v1";
const localApiHosts = new Set(["127.0.0.1", "localhost", "::1", "[::1]"]);

function assertLocalApiBaseUrl(): void {
  const hostname = new URL(apiBaseUrl).hostname.toLowerCase();
  if (!localApiHosts.has(hostname)) {
    throw new Error("E2E account registration requires a local API base URL");
  }
}
const previewUrl = "http://127.0.0.1:4174";
const apiOrigin = new URL(apiBaseUrl).origin;
const password = "Passw0rd!x";

function uniqueSuffix(): string {
  return `${Date.now().toString(36)}${randomUUID().replace(/-/g, "").slice(0, 8)}`;
}

interface TestAccount {
  username: string;
  email: string;
}

function makeAccount(prefix: string, suffix: string): TestAccount {
  const username = `${prefix}_${suffix}`;
  return { username, email: `${username}@example.com` };
}

async function registerAccount(
  apiRequest: typeof request,
  username: string,
  email: string,
): Promise<void> {
  assertLocalApiBaseUrl();
  const context = await apiRequest.newContext();
  try {
    const response = await context.post(`${apiBaseUrl}/v1/auth/email/register`, {
      data: { username, email, password, trust_device: false },
    });
    expect(response.status()).toBe(201);
  } finally {
    await context.dispose();
  }
}

let accountA: TestAccount;
let accountB: TestAccount;

test.beforeAll(async () => {
  const suffix = uniqueSuffix();
  accountA = makeAccount("sync_e2e_a", suffix);
  accountB = makeAccount("sync_e2e_b", suffix);
  await registerAccount(request, accountA.username, accountA.email);
  await registerAccount(request, accountB.username, accountB.email);
});

async function headerShowsUser(page: Page, username: string): Promise<void> {
  await expect(page.locator("header").getByText(username, { exact: true })).toBeVisible();
}

async function loginThroughUi(page: Page, username: string): Promise<void> {
  await page.goto(previewUrl, { waitUntil: "domcontentloaded" });
  await page.locator(".login-trigger").click();
  const modal = page.locator(".login-modal");
  await expect(modal).toBeVisible();
  await modal.getByText("密码登录", { exact: true }).click();
  await modal.getByPlaceholder("输入用户名或邮箱").fill(username);
  await modal.getByPlaceholder("输入登录密码").fill(password);
  await modal.getByRole("button", { name: "登录", exact: true }).click();
  await headerShowsUser(page, username);
  await expect(modal).toBeHidden();
}

async function logoutThroughUi(page: Page): Promise<void> {
  const trigger = page.locator(".user-trigger");
  await expect(trigger).toBeEnabled();
  await trigger.click();
  await page.getByText("退出登录", { exact: true }).click();
  await expect(page.locator(".login-trigger")).toBeVisible();
}

async function readPreviewUsername(page: Page): Promise<string | null> {
  return page.evaluate(() => {
    const raw = localStorage.getItem("astrhub_user_preview_v1");
    if (!raw) return null;
    const value = JSON.parse(raw).value as Record<string, unknown>;
    const username =
      value.username ?? value.public_username ?? value.internal_username ?? value.github_login;
    return typeof username === "string" ? username : null;
  });
}

interface IdentityWatch {
  initialHeader: string;
  initialPreview: string | null;
  headers: string[];
  previews: Array<string | null>;
}

async function startIdentityWatch(page: Page): Promise<void> {
  await page.evaluate((key) => {
    const readPreview = (): string | null => {
      try {
        const raw = localStorage.getItem(key);
        if (!raw) return null;
        const value = (JSON.parse(raw).value ?? {}) as Record<string, unknown>;
        const username =
          value.username ?? value.public_username ?? value.internal_username ?? value.github_login;
        return typeof username === "string" ? username : null;
      } catch {
        return null;
      }
    };
    const headerElement = document.querySelector<HTMLElement>("header .user-name");
    if (!headerElement) throw new Error("header user name is not rendered");
    const readHeader = () => headerElement.textContent?.trim() ?? "";
    const state: IdentityWatch & { onStorage?: (event: StorageEvent) => void } = {
      initialHeader: readHeader(),
      initialPreview: readPreview(),
      headers: [],
      previews: [],
    };
    (window as unknown as { identityWatch?: typeof state }).identityWatch = state;
    const rememberHeader = (value: string | null | undefined) => {
      const text = (value ?? "").trim();
      if (text) state.headers.push(text);
    };
    const rememberPreview = () => {
      state.previews.push(readPreview());
    };
    rememberHeader(state.initialHeader);
    rememberPreview();

    const observer = new MutationObserver((records) => {
      for (const record of records) {
        if (record.type === "characterData") {
          rememberHeader(record.oldValue);
          rememberHeader(record.target.textContent);
          continue;
        }
        record.addedNodes.forEach((node) => rememberHeader(node.textContent));
        record.removedNodes.forEach((node) => rememberHeader(node.textContent));
      }
      rememberHeader(readHeader());
    });
    observer.observe(headerElement, {
      childList: true,
      characterData: true,
      characterDataOldValue: true,
      subtree: true,
    });

    const originalSetItem = window.localStorage.setItem.bind(window.localStorage);
    const originalRemoveItem = window.localStorage.removeItem.bind(window.localStorage);
    Storage.prototype.setItem = function (this: Storage, itemKey: string, value: string) {
      const result = originalSetItem(itemKey, value);
      if (itemKey === key) rememberPreview();
      return result;
    };
    Storage.prototype.removeItem = function (this: Storage, itemKey: string) {
      const result = originalRemoveItem(itemKey);
      if (itemKey === key) rememberPreview();
      return result;
    };
    state.onStorage = (event: StorageEvent) => {
      if (event.key !== key && event.key !== null) return;
      rememberPreview();
      rememberHeader(readHeader());
    };
    window.addEventListener("storage", state.onStorage);
  }, previewKey);
}

async function readIdentityWatch(page: Page): Promise<IdentityWatch> {
  return page.evaluate(() => {
    const state = (window as unknown as { identityWatch?: IdentityWatch }).identityWatch;
    if (!state) throw new Error("identity watch is not installed");
    return {
      initialHeader: state.initialHeader,
      initialPreview: state.initialPreview,
      headers: [...state.headers],
      previews: [...state.previews],
    };
  });
}

function expectIdentityWatchClean(watch: IdentityWatch, expected: string, forbidden: string): void {
  expect(watch.initialHeader).toBe(expected);
  expect(watch.initialPreview).toBe(expected);
  expect(watch.headers).toContain(expected);
  expect(watch.headers).not.toContain(forbidden);
  expect(watch.previews).toContain(expected);
  expect(watch.previews).not.toContain(forbidden);
  expect(watch.previews.every((value) => value === null || value === expected)).toBe(true);
}

async function waitForAnimationFrames(page: Page): Promise<void> {
  await page.evaluate(
    () =>
      new Promise<void>((resolve) => {
        requestAnimationFrame(() => requestAnimationFrame(() => resolve()));
      }),
  );
}

async function readServerMe(
  page: Page,
): Promise<{ status: number; publicUsername: string | null }> {
  return page.evaluate(async (baseUrl) => {
    const response = await fetch(`${baseUrl}/v1/me`, { credentials: "include" });
    if (!response.ok) return { status: response.status, publicUsername: null };
    const payload = (await response.json()) as { public_username?: string };
    return { status: response.status, publicUsername: payload.public_username ?? null };
  }, apiBaseUrl);
}

interface SyncTraffic {
  me: number;
  unread: number;
  previewEvents: number;
}

// Counts real /v1/me and unread-count requests plus cross-tab preview storage events; nothing is
// intercepted or mocked.
function watchSyncTraffic(page: Page): () => Promise<SyncTraffic> {
  let me = 0;
  let unread = 0;
  page.on("request", (request) => {
    const url = new URL(request.url());
    if (url.origin !== apiOrigin) return;
    if (url.pathname === "/v1/me") me += 1;
    if (url.pathname === "/v1/me/notifications/unread-count") unread += 1;
  });
  return async () => ({
    me,
    unread,
    previewEvents: await page.evaluate(
      () => (window as unknown as { previewStorageEvents?: number }).previewStorageEvents ?? 0,
    ),
  });
}

async function trackPreviewStorageEvents(context: BrowserContext): Promise<void> {
  await context.addInitScript(() => {
    const state = window as unknown as { previewStorageEvents?: number };
    state.previewStorageEvents = 0;
    window.addEventListener("storage", (event) => {
      if (event.key === "astrhub_user_preview_v1") {
        state.previewStorageEvents = (state.previewStorageEvents ?? 0) + 1;
      }
    });
  });
}

// Once both tabs agree on the account, no further identity traffic may be exchanged for 2 seconds.
async function expectSyncTrafficSettled(readers: Array<() => Promise<SyncTraffic>>): Promise<void> {
  const snapshot = async () => Promise.all(readers.map((read) => read()));
  await new Promise((resolve) => setTimeout(resolve, 300));
  const before = await snapshot();
  for (let sample = 0; sample < 10; sample += 1) {
    await new Promise((resolve) => setTimeout(resolve, 200));
    expect(await snapshot(), `sample ${sample}`).toEqual(before);
  }
}

test("a second tab switches the first tab to the account it signs in", async ({ browser }) => {
  const context: BrowserContext = await browser.newContext({
    baseURL: previewUrl,
    timezoneId: "Asia/Shanghai",
  });
  try {
    await trackPreviewStorageEvents(context);
    const page1 = await context.newPage();
    const traffic1 = watchSyncTraffic(page1);
    await loginThroughUi(page1, accountA.username);

    const page2 = await context.newPage();
    const traffic2 = watchSyncTraffic(page2);
    await page2.goto(previewUrl, { waitUntil: "domcontentloaded" });
    await headerShowsUser(page2, accountA.username);
    await logoutThroughUi(page2);
    await loginThroughUi(page2, accountB.username);

    await headerShowsUser(page2, accountB.username);
    await expect(page1.locator("header").getByText(accountB.username, { exact: true })).toBeVisible(
      {
        timeout: 10_000,
      },
    );
    await expect(page1.locator(".user-trigger")).toHaveAttribute("aria-busy", "false");
    expect(await readPreviewUsername(page1)).toBe(accountB.username);
    expect(await readPreviewUsername(page2)).toBe(accountB.username);

    await expectSyncTrafficSettled([traffic1, traffic2]);

    const me = (await page1.evaluate(
      (baseUrl) =>
        fetch(`${baseUrl}/v1/me`, { credentials: "include" }).then((response) => response.json()),
      apiBaseUrl,
    )) as { public_username?: string };
    expect(me.public_username).toBe(accountB.username);
  } finally {
    await context.close();
  }
});

test("a late /v1/me response cannot restore the account that signed out", async ({ browser }) => {
  const context: BrowserContext = await browser.newContext({
    baseURL: previewUrl,
    timezoneId: "Asia/Shanghai",
  });
  let release: () => void = () => undefined;
  try {
    await trackPreviewStorageEvents(context);
    const page1 = await context.newPage();
    const traffic1 = watchSyncTraffic(page1);
    await loginThroughUi(page1, accountA.username);

    const page2 = await context.newPage();
    const traffic2 = watchSyncTraffic(page2);
    let held = 0;
    let fetched: () => void = () => undefined;
    const gate = new Promise<void>((resolve) => {
      release = resolve;
    });
    const responseFetched = new Promise<void>((resolve) => {
      fetched = resolve;
    });
    await page2.route("**/v1/me", async (route) => {
      held += 1;
      if (held > 1) return route.continue();
      const response = await route.fetch();
      fetched();
      await gate;
      await route.fulfill({ response });
    });
    await page2.goto(previewUrl, { waitUntil: "domcontentloaded" });
    await responseFetched;

    await logoutThroughUi(page1);
    await loginThroughUi(page1, accountB.username);
    await headerShowsUser(page2, accountB.username);
    await expect(page2.locator(".user-trigger")).toHaveAttribute("aria-busy", "false");

    await startIdentityWatch(page1);
    await startIdentityWatch(page2);
    const delayedResponse = page2.waitForResponse((response) => {
      const url = new URL(response.url());
      return url.origin === apiOrigin && url.pathname === "/v1/me" && response.status() === 200;
    });
    release();
    const response = await delayedResponse;
    expect(await response.finished()).toBeNull();
    await Promise.all([waitForAnimationFrames(page1), waitForAnimationFrames(page2)]);

    expectIdentityWatchClean(await readIdentityWatch(page1), accountB.username, accountA.username);
    expectIdentityWatchClean(await readIdentityWatch(page2), accountB.username, accountA.username);
    await expect(
      page2.locator("header").getByText(accountB.username, { exact: true }),
    ).toBeVisible();
    await expect(page2.locator("header").getByText(accountA.username, { exact: true })).toHaveCount(
      0,
    );
    expect(await readPreviewUsername(page1)).toBe(accountB.username);
    expect(await readPreviewUsername(page2)).toBe(accountB.username);
    await expect(page1.locator(".user-trigger")).toHaveAttribute("aria-busy", "false");
    await expect(page2.locator(".user-trigger")).toHaveAttribute("aria-busy", "false");
    await expectSyncTrafficSettled([traffic1, traffic2]);
    const me = await readServerMe(page2);
    expect(me.status).toBe(200);
    expect(me.publicUsername).toBe(accountB.username);
  } finally {
    release();
    await context.close();
  }
});

test("signing out in one tab signs out the other tab", async ({ browser }) => {
  const context: BrowserContext = await browser.newContext({
    baseURL: previewUrl,
    timezoneId: "Asia/Shanghai",
  });
  try {
    const page1 = await context.newPage();
    const page2 = await context.newPage();
    await Promise.all([
      page1.goto(previewUrl, { waitUntil: "domcontentloaded" }),
      page2.goto(previewUrl, { waitUntil: "domcontentloaded" }),
    ]);

    await loginThroughUi(page1, accountA.username);
    await expect(page2.locator("header").getByText(accountA.username, { exact: true })).toBeVisible(
      {
        timeout: 10_000,
      },
    );

    await logoutThroughUi(page2);
    await expect(page1.locator(".login-trigger")).toBeVisible({ timeout: 10_000 });
    expect(await readPreviewUsername(page1)).toBeNull();
    expect(await readPreviewUsername(page2)).toBeNull();

    const status = await page1.evaluate(
      (baseUrl) =>
        fetch(`${baseUrl}/v1/me`, { credentials: "include" }).then((response) => response.status),
      apiBaseUrl,
    );
    expect(status).toBe(401);
  } finally {
    await context.close();
  }
});

test("login and logout still sync across tabs when preview cache writes are rejected", async ({
  browser,
}) => {
  const context: BrowserContext = await browser.newContext({
    baseURL: previewUrl,
    timezoneId: "Asia/Shanghai",
  });
  try {
    await context.addInitScript((key) => {
      const originalSetItem = window.localStorage.setItem.bind(window.localStorage);
      Storage.prototype.setItem = function (this: Storage, itemKey: string, value: string) {
        if (this === window.localStorage && itemKey === key) {
          throw new DOMException("Quota exceeded", "QuotaExceededError");
        }
        return originalSetItem(itemKey, value);
      };
    }, previewKey);

    const page1 = await context.newPage();
    const page2 = await context.newPage();
    await Promise.all([
      page1.goto(previewUrl, { waitUntil: "domcontentloaded" }),
      page2.goto(previewUrl, { waitUntil: "domcontentloaded" }),
    ]);
    await expect(page1.locator(".login-trigger")).toBeVisible();
    await expect(page2.locator(".login-trigger")).toBeVisible();
    const storageProbe = await page1.evaluate((key) => {
      let previewError = "";
      try {
        localStorage.setItem(key, "{}");
      } catch (error) {
        previewError = error instanceof DOMException ? error.name : "unknown";
      }
      localStorage.setItem("astrhub_e2e_storage_probe", "ok");
      const otherValue = localStorage.getItem("astrhub_e2e_storage_probe");
      localStorage.removeItem("astrhub_e2e_storage_probe");
      return { previewError, otherValue };
    }, previewKey);
    expect(storageProbe).toEqual({ previewError: "QuotaExceededError", otherValue: "ok" });

    await loginThroughUi(page1, accountA.username);
    await headerShowsUser(page2, accountA.username);
    await expect(page2.locator(".user-trigger")).toHaveAttribute("aria-busy", "false");
    expect(await readPreviewUsername(page1)).toBeNull();
    expect(await readPreviewUsername(page2)).toBeNull();

    await logoutThroughUi(page1);
    await expect(page2.locator(".login-trigger")).toBeVisible({ timeout: 10_000 });
    expect(await readPreviewUsername(page1)).toBeNull();
    expect(await readPreviewUsername(page2)).toBeNull();
    await expect(page2.locator(".user-trigger")).toHaveCount(0);
    expect(await readServerMe(page1)).toEqual({ status: 401, publicUsername: null });
  } finally {
    await context.close();
  }
});
