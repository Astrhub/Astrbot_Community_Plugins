/// <reference types="node" />
import { expect, request, test, type BrowserContext, type Page } from "@playwright/test";

test.use({ timezoneId: "Asia/Shanghai" });

const apiBaseUrl = process.env.VITE_API_BASE_URL ?? "http://127.0.0.1:8787";
const previewUrl = "http://127.0.0.1:4174";
const password = "Passw0rd!x";

function uniqueSuffix(): string {
  const timestamp = Date.now().toString(36);
  const random = Math.random().toString(36).slice(2, 8).padEnd(6, "0");
  return `${timestamp}${random}`;
}

function makeAccount(prefix: string, suffix: string): { username: string; email: string } {
  const username = `${prefix}_${suffix}`;
  return { username, email: `${username}@example.com` };
}

async function registerAccount(
  apiRequest: typeof request,
  username: string,
  email: string,
): Promise<void> {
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

test("a second tab switches the first tab to the account it signs in", async ({ browser }) => {
  const suffix = uniqueSuffix();
  const accountA = makeAccount("sync_first_a", suffix);
  const accountB = makeAccount("sync_first_b", suffix);
  await registerAccount(request, accountA.username, accountA.email);
  await registerAccount(request, accountB.username, accountB.email);

  const context: BrowserContext = await browser.newContext({
    baseURL: previewUrl,
    timezoneId: "Asia/Shanghai",
  });
  try {
    const page1 = await context.newPage();
    await loginThroughUi(page1, accountA.username);

    const page2 = await context.newPage();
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
  const suffix = uniqueSuffix();
  const accountA = makeAccount("sync_late_a", suffix);
  const accountB = makeAccount("sync_late_b", suffix);
  await registerAccount(request, accountA.username, accountA.email);
  await registerAccount(request, accountB.username, accountB.email);

  const context: BrowserContext = await browser.newContext({
    baseURL: previewUrl,
    timezoneId: "Asia/Shanghai",
  });
  let release: () => void = () => undefined;
  try {
    const page1 = await context.newPage();
    await loginThroughUi(page1, accountA.username);

    const page2 = await context.newPage();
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

    release();
    await page2.waitForTimeout(500);

    await expect(
      page2.locator("header").getByText(accountB.username, { exact: true }),
    ).toBeVisible();
    await expect(page2.locator("header").getByText(accountA.username, { exact: true })).toHaveCount(
      0,
    );
    expect(await readPreviewUsername(page2)).toBe(accountB.username);
  } finally {
    release();
    await context.close();
  }
});

test("signing out in one tab signs out the other tab", async ({ browser }) => {
  const suffix = uniqueSuffix();
  const account = makeAccount("sync_logout", suffix);
  await registerAccount(request, account.username, account.email);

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

    await loginThroughUi(page1, account.username);
    await expect(page2.locator("header").getByText(account.username, { exact: true })).toBeVisible({
      timeout: 10_000,
    });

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
