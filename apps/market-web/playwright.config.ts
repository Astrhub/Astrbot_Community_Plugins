/// <reference types="node" />

import { defineConfig } from "@playwright/test";

const apiBaseUrl = process.env.VITE_API_BASE_URL;
if (!apiBaseUrl) throw new Error("VITE_API_BASE_URL is required for Playwright tests");
const port = Number(process.env.E2E_WEB_PORT || "4174");
const webBaseUrl = `http://127.0.0.1:${port}`;

export default defineConfig({
  testDir: "./e2e",
  testMatch: "**/*.pw.ts",
  fullyParallel: false,
  forbidOnly: Boolean(process.env.CI),
  retries: 0,
  workers: 1,
  reporter: "line",
  timeout: 60_000,
  expect: { timeout: 10_000 },
  use: {
    baseURL: webBaseUrl,
    browserName: "chromium",
    locale: "zh-CN",
    trace: "retain-on-failure",
    screenshot: "only-on-failure",
  },
  webServer: {
    command: `npm run build && npm run preview -- --host 127.0.0.1 --port ${port}`,
    url: webBaseUrl,
    reuseExistingServer: false,
    env: { VITE_API_BASE_URL: apiBaseUrl },
    timeout: 120_000,
  },
});
