/// <reference types="node" />

import { mkdir, readFile } from "node:fs/promises";
import path from "node:path";
import { strToU8, zipSync } from "fflate";
import { expect, test, type Browser, type Page, type Route, type TestInfo } from "@playwright/test";
import type { ArtifactGroup } from "../src/types/artifacts";

type FixtureMode = "loaded" | "loading" | "empty" | "error";

const now = "2026-07-17T04:00:00Z";
function zipBytes(source: string): Buffer {
  return Buffer.from(
    zipSync({
      "metadata.yaml": strToU8(
        "name: astrbot_plugin_audit_guard\ndesc: Demo\nversion: 1.0.0\nauthor: Alice\nrepo: https://github.com/demo/audit-guard\n",
      ),
      "main.py": strToU8(source),
    }),
  );
}

function artifact(id: "artifact-alpha" | "artifact-beta") {
  const second = id === "artifact-beta";
  return {
    id,
    plugin_id: second ? "astrbot_plugin_beta" : "astrbot_plugin_audit_guard",
    plugin_name: second ? "Beta 工具集" : "审查护栏",
    plugin_repo: second ? "https://github.com/demo/beta" : "https://github.com/demo/audit-guard",
    version: second ? "2.1.0" : "1.4.0",
    normalized_version: second ? "2.1.0" : "1.4.0",
    repo_version: second ? "2.1.0" : "1.5.0",
    published_version: second ? "2.0.0" : "1.3.0",
    source_type: "github",
    source_ref: second ? "v2.1.0" : "refs/heads/main",
    source_commit_sha: second ? "b".repeat(40) : "a".repeat(40),
    archive_sha256: second ? "b".repeat(64) : "a".repeat(64),
    size_bytes: second ? 98_304 : 131_072,
    review_status: "pending_review",
    publication_status: "unpublished",
    risk_level: second ? "low" : "high",
    download_url: null,
    submitted_by: "review-author",
    owner_user_id: "user-author",
    suggested_category: second ? "utilities" : "productivity",
    category_confidence: second ? 0.82 : 0.91,
    category_reason: "基于 metadata、README 与入口能力的自动审查建议",
    policy_version_id: "policy-2026-07",
    review_coverage: {
      routing: {
        route: "manual_review",
        target_status: "pending_review",
        reason_codes: ["deterministic_finding_requires_review"],
      },
    },
    created_at: now,
    updated_at: now,
  };
}

function detail(id: "artifact-alpha" | "artifact-beta") {
  const isBeta = id === "artifact-beta";
  return {
    artifact: artifact(id),
    external_review: {
      request_id: `${id}-ext-req`,
      attempt: 1,
      reviewer_id: "external-reviewer-1",
      policy_version_id: "policy-2026-07",
      phase: isBeta ? "completed" : "degraded",
      request_state: "terminal",
      queue_position: isBeta ? null : 2,
      queued_at: "2026-07-17T03:58:00Z",
      started_at: "2026-07-17T03:58:30Z",
      last_heartbeat_at: now,
      deadline_at: "2026-07-17T04:33:00Z",
      finished_at: now,
      terminal_status: isBeta ? "completed" : "degraded",
      terminal_reason: isBeta ? "" : "ocr_partial",
      degradation_reasons: isBeta ? [] : ["ocr_partial"],
      policy_compatible: true,
      incompatible_stages: [],
    },
    runs: [
      {
        id: `${id}-archive-verify`,
        artifact_id: id,
        type: "archive_verify",
        status: "succeeded",
        attempt: 1,
        advisory: false,
        label: "确定性检查",
        summary: "远端归档完整性与文件树摘要核验通过。",
        tool_name: "archive-verify",
        tool_version: "1.2.0",
        policy_version_id: "policy-2026-07",
        coverage: { target_status: "completed" },
        created_at: now,
        completed_at: now,
      },
      {
        id: `${id}-runtime`,
        artifact_id: id,
        type: "runtime",
        status: "succeeded",
        attempt: 1,
        advisory: false,
        label: "确定性检查",
        summary: "隔离容器完成安装、导入、启动与 handler 注册检查。",
        tool_name: "astrbot-runtime-probe",
        tool_version: "4.26.6",
        policy_version_id: "policy-2026-07",
        coverage: { target_status: "manual_review" },
        astrbot_version: "4.26.6",
        python_version: "3.12",
        created_at: now,
        completed_at: now,
      },
      {
        id: `${id}-llm`,
        artifact_id: id,
        type: "llm_summary",
        status: "succeeded",
        attempt: 1,
        advisory: true,
        label: "自动审查建议",
        summary: "建议人工核对网络访问范围；该建议不构成最终安全背书。",
        model: "review-adapter-contract",
        policy_version_id: "policy-2026-07",
        coverage: { outcome: "advisory" },
        created_at: now,
        completed_at: now,
      },
    ],
    findings:
      id === "artifact-beta"
        ? []
        : [
            {
              id: "finding-network",
              artifact_id: id,
              run_id: `${id}-static`,
              fingerprint: "network-fingerprint",
              rule_id: "STATIC.NETWORK_DYNAMIC_HOST",
              file_path: "main.py",
              line_start: 42,
              line_end: 42,
              severity: "high",
              category: "network",
              message:
                '<img src="x" onerror="window.__workbenchXss=1"> 入口读取动态主机配置，需要人工核对允许范围。',
              suggestion: "限制目标域名并在运行时策略中声明。",
              evidence_excerpt: "target = config.get('endpoint')",
              confidence: 1,
              status: "open",
              source: "static",
              deterministic: true,
              advisory: false,
              label: "确定性检查",
              affects_current_release: false,
              version: 1,
              created_at: now,
            },
          ],
    decisions: [],
  };
}

function filesPayload(id: string) {
  return {
    artifact_id: id,
    tree_sha256: "c".repeat(64),
    items: [
      {
        id: `${id}-main`,
        artifact_id: id,
        path: "main.py",
        language: "python",
        mime_type: "text/x-python",
        sha256: "d".repeat(64),
        size_bytes: 512,
        line_count: 3,
        is_text: true,
        is_entrypoint: true,
        is_reachable: true,
        graph_status: "complete",
        content_available: true,
      },
    ],
    total: 1,
    limit: 200,
    offset: 0,
  };
}

async function json(route: Route, body: unknown, status = 200): Promise<void> {
  await route.fulfill({
    status,
    contentType: "application/json; charset=utf-8",
    body: JSON.stringify(body),
  });
}

type QueueRecord = Omit<ReturnType<typeof artifact>, "id"> & { id: string };

function queueResponse(url: URL, records: QueueRecord[], pluginId?: string) {
  const status = url.searchParams.get("status") ?? "pending_review";
  const risk = url.searchParams.get("risk_level");
  const limit = Number(url.searchParams.get("limit") ?? 20);
  const offset = Number(url.searchParams.get("offset") ?? 0);
  const matches = records.filter((item) => {
    const exception =
      item.review_status === "processing_failed" ||
      ["publish_failed", "revoke_failed"].includes(item.publication_status);
    return (
      (!risk || item.risk_level === risk) &&
      (status === "all" || (status === "exceptions" ? exception : item.review_status === status))
    );
  });
  const page = <T>(items: T[], start = offset, end = start + limit) => {
    const slice = items.slice(start, end);
    return {
      items: slice,
      limit,
      offset: slice.length ? start : offset,
      has_more: slice.length > 0 && end < items.length,
    };
  };
  if (pluginId !== undefined) return page(matches.filter((item) => item.plugin_id === pluginId));
  const groups = new Map<string, ArtifactGroup>();
  for (const { plugin_id, plugin_name, plugin_repo, id } of matches) {
    const group = groups.get(plugin_id);
    if (group) {
      group.version_count++;
    } else {
      groups.set(plugin_id, {
        plugin_id,
        plugin_name,
        plugin_repo,
        version_count: 1,
        first_artifact_id: id,
      });
    }
  }
  const ordered = [...groups.values()];
  const after = url.searchParams.get("after");
  const before = url.searchParams.get("before");
  if (!after && !before) return page(ordered);
  const boundary = records.findIndex((item) => item.id === (after || before));
  if (boundary < 0) return page([]);
  const prefix = new Set(records.slice(0, boundary + (after ? 1 : 0)).map((item) => item.id));
  const preceding = ordered.filter((group) => prefix.has(group.first_artifact_id)).length;
  return before
    ? page(ordered, Math.max(0, preceding - limit), preceding)
    : page(ordered, preceding);
}

async function installApi(
  page: Page,
  mode: FixtureMode,
  unknown: string[],
  queue: QueueRecord[],
): Promise<void> {
  await page.route("**/v1/**", async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    const { pathname } = url;

    if (pathname === "/v1/site") return json(route, {});
    if (pathname === "/v1/setup/status") {
      return json(route, {
        required: false,
        missing: [],
        database_configured: true,
        redis_configured: true,
        saved_setup: {},
        restart_required: false,
      });
    }
    if (pathname === "/v1/plugins") return json(route, { items: [] });
    if (pathname === "/v1/plugins/astrbot_plugin_audit_guard") {
      return json(route, {
        id: "astrbot_plugin_audit_guard",
        name: "astrbot_plugin_audit_guard",
        display_name: "审查护栏",
        status: "listed",
        version: "1.4.0",
        repo: "https://github.com/demo/audit-guard",
        author: "review-author",
        owner_user_id: "owner-1",
        cdn_enabled: true,
        hosting_mode: "git",
      });
    }
    if (pathname === "/v1/me/plugins") return json(route, { items: [], delegated_items: [] });
    if (pathname === "/v1/me/notifications/unread-count") return json(route, { count: 0 });
    if (pathname === "/v1/me") {
      return json(route, {
        id: "admin-1",
        role: "core_admin",
        github_login: "reviewer",
        username: "reviewer",
        internal_username: "reviewer",
      });
    }
    if (pathname === "/v1/admin/artifact-groups") {
      if (mode === "loading") await new Promise((resolve) => setTimeout(resolve, 2_200));
      return json(route, queueResponse(url, queue));
    }
    const versions = pathname.match(/^\/v1\/admin\/artifact-groups\/([^/]+)\/versions$/);
    if (versions) return json(route, queueResponse(url, queue, decodeURIComponent(versions[1]!)));

    const contextMatch = pathname.match(
      /^\/v1\/artifacts\/(artifact-(?:alpha|beta))\/review-context$/,
    );
    if (contextMatch) {
      const payload = detail(contextMatch[1] as "artifact-alpha" | "artifact-beta");
      return json(route, {
        artifact: queue.find((item) => item.id === contextMatch[1]) ?? payload.artifact,
        decisions: payload.decisions,
      });
    }
    const detailMatch = pathname.match(/^\/v1\/artifacts\/(artifact-(?:alpha|beta))$/);
    if (detailMatch) {
      const payload = detail(detailMatch[1] as "artifact-alpha" | "artifact-beta");
      return json(route, {
        ...payload,
        artifact: queue.find((item) => item.id === detailMatch[1]) ?? payload.artifact,
      });
    }
    const filesMatch = pathname.match(/^\/v1\/artifacts\/(artifact-(?:alpha|beta))\/files$/);
    if (filesMatch) {
      if (mode === "error") {
        return json(
          route,
          { detail: { code: "tool_unavailable", message: "文件索引暂时不可用" } },
          503,
        );
      }
      return json(route, filesPayload(filesMatch[1]));
    }
    const contentMatch = pathname.match(
      /^\/v1\/artifacts\/(artifact-(?:alpha|beta))\/files\/(.+)\/content$/,
    );
    if (contentMatch) {
      const payload = filesPayload(contentMatch[1]);
      return json(route, {
        artifact_id: contentMatch[1],
        tree_sha256: payload.tree_sha256,
        file: payload.items[0],
        encoding: "utf-8",
        start_line: 1,
        end_line: 3,
        total_lines: 3,
        truncated: false,
        lines: [
          { number: 1, text: "from astrbot.api.event import filter" },
          { number: 2, text: "class Main:" },
          { number: 3, text: "    pass" },
        ],
      });
    }
    const diffMatch = pathname.match(/^\/v1\/artifacts\/(artifact-(?:alpha|beta))\/diff$/);
    if (diffMatch) {
      return json(route, {
        artifact_id: diffMatch[1],
        tree_sha256: "c".repeat(64),
        items: [],
        total: 0,
        limit: 100,
        offset: 0,
      });
    }
    const commentsMatch = pathname.match(/^\/v1\/artifacts\/(artifact-(?:alpha|beta))\/comments$/);
    if (commentsMatch) {
      return json(route, {
        artifact_id: commentsMatch[1],
        items: [],
        total: 0,
        limit: 100,
        offset: 0,
      });
    }
    const historyMatch = pathname.match(/^\/v1\/artifacts\/(artifact-(?:alpha|beta))\/history$/);
    if (historyMatch) {
      return json(route, {
        artifact_id: historyMatch[1],
        items: [],
        has_more: false,
        next_cursor: null,
      });
    }

    unknown.push(`${request.method()} ${pathname}`);
    return json(route, { detail: `Unhandled visual fixture route: ${pathname}` }, 404);
  });
}

async function createPage(
  browser: Browser,
  viewport: { width: number; height: number },
  mode: FixtureMode,
  unknown: string[],
  queue: QueueRecord[] = mode === "empty"
    ? [{ ...artifact("artifact-beta"), review_status: "approved" }]
    : [artifact("artifact-alpha"), artifact("artifact-beta")],
) {
  const context = await browser.newContext({ viewport, deviceScaleFactor: 1, locale: "zh-CN" });
  const page = await context.newPage();
  const problems: string[] = [];
  page.on("pageerror", (error) => problems.push(`pageerror: ${error.message}`));
  page.on("console", (message) => {
    const expected503 = mode === "error" && message.text().includes("503 (Service Unavailable)");
    if (message.type() === "error" && !expected503) {
      problems.push(`console: ${message.text()}`);
    }
  });
  await installApi(page, mode, unknown, queue);
  return { context, page, problems };
}

async function auditLayout(page: Page) {
  return page.evaluate(() => {
    const root = document.documentElement;
    const overlaps: string[] = [];
    const selectors = [
      ".workbench-header",
      ".workbench-header__actions",
      ".review-sidebar__filters",
      ".summary-tags",
      ".run-item__title",
      ".finding-item__title",
    ].join(",");
    for (const container of document.querySelectorAll(selectors)) {
      const children = [...container.children].filter((node) => {
        const rect = node.getBoundingClientRect();
        const style = getComputedStyle(node);
        return (
          style.display !== "none" &&
          style.visibility !== "hidden" &&
          rect.width > 1 &&
          rect.height > 1
        );
      });
      for (let leftIndex = 0; leftIndex < children.length; leftIndex += 1) {
        for (let rightIndex = leftIndex + 1; rightIndex < children.length; rightIndex += 1) {
          const left = children[leftIndex].getBoundingClientRect();
          const right = children[rightIndex].getBoundingClientRect();
          const width = Math.min(left.right, right.right) - Math.max(left.left, right.left);
          const height = Math.min(left.bottom, right.bottom) - Math.max(left.top, right.top);
          if (width > 2 && height > 2) {
            overlaps.push(
              `${container.className}: ${children[leftIndex].className} <> ${children[rightIndex].className}`,
            );
          }
        }
      }
    }
    return {
      viewportWidth: root.clientWidth,
      scrollWidth: root.scrollWidth,
      horizontalOverflow: Math.max(0, root.scrollWidth - root.clientWidth),
      overlaps,
    };
  });
}

async function expectLayout(page: Page, label: string): Promise<void> {
  const result = await auditLayout(page);
  expect(result.horizontalOverflow, `${label}: global horizontal overflow`).toBeLessThanOrEqual(1);
  expect(result.overlaps, `${label}: key sibling overlap`).toEqual([]);
}

async function capture(
  page: Page,
  testInfo: TestInfo,
  name: string,
  fullPage = true,
): Promise<void> {
  const evidenceDirectory = process.env.WORKBENCH_EVIDENCE_DIR;
  const output = evidenceDirectory
    ? path.resolve(evidenceDirectory, `${name}.png`)
    : testInfo.outputPath(`${name}.png`);
  await mkdir(path.dirname(output), { recursive: true });
  await page.screenshot({ path: output, fullPage, animations: "disabled" });
  const png = await readFile(output);
  expect(png.subarray(0, 8).toString("hex"), `${name}: PNG signature`).toBe("89504e470d0a1a0a");
  const hasMultipleColors = await page.evaluate(async (base64) => {
    const bytes = Uint8Array.from(atob(base64), (char) => char.charCodeAt(0));
    const bitmap = await createImageBitmap(new Blob([bytes], { type: "image/png" }));
    try {
      const thumbnail = new OffscreenCanvas(64, 64);
      const context = thumbnail.getContext("2d");
      if (!context) throw new Error("Cannot read screenshot pixels");
      context.drawImage(bitmap, 0, 0, thumbnail.width, thumbnail.height);
      const { data } = context.getImageData(0, 0, thumbnail.width, thumbnail.height);
      return data.some((channel, i) => channel !== data[i % 4]);
    } finally {
      bitmap.close();
    }
  }, png.toString("base64"));
  expect(hasMultipleColors, `${name}: screenshot must not be a solid color`).toBe(true);
}

test("workbench renders loaded, loading, empty, error, and mobile queue states", async ({
  browser,
}, testInfo) => {
  const unknown: string[] = [];

  {
    const { context, page, problems } = await createPage(
      browser,
      { width: 1_440, height: 1_000 },
      "loading",
      unknown,
    );
    await page.goto("/plugin-workbench", { waitUntil: "domcontentloaded" });
    await expect(page.getByRole("heading", { name: "版本审查队列" })).toBeVisible();
    await expect(page.locator(".review-workspace__sidebar .n-spin-body")).toBeVisible();
    await expect(page.locator(".review-workspace__sidebar .artifact-row")).toHaveCount(0);
    await expect(page.getByText("正在加载插件队列…", { exact: true })).toBeVisible();
    await capture(page, testInfo, "workbench-loading-desktop", false);
    await expect(page.locator(".plugin-group__toggle").first()).toBeVisible();
    await expect(page.locator(".review-workspace__sidebar .n-spin-body")).toBeHidden();
    expect(problems).toEqual([]);
    await context.close();
  }

  {
    const { context, page, problems } = await createPage(
      browser,
      { width: 1_440, height: 1_000 },
      "loaded",
      unknown,
    );
    await page.goto("/plugin-workbench", { waitUntil: "domcontentloaded" });
    const sidebar = page.locator(".review-workspace__sidebar");
    const groups = sidebar.locator(".plugin-group__toggle");
    await expect(groups).toHaveCount(2);
    await expect(sidebar.locator(".artifact-row")).toHaveCount(0);
    await expect(page.getByText("外部审查状态", { exact: true })).toBeVisible();
    await expect(page.getByText("归档完整性校验", { exact: true })).toBeVisible();
    await expect(page.getByText("LLM 汇总审查（历史记录）", { exact: true })).toBeVisible();
    await expect(page.getByText("入口读取动态主机配置", { exact: false })).toBeVisible();
    await expect(page.getByText("<img", { exact: false })).toBeVisible();
    await expect(page.locator('img[src="x"]')).toHaveCount(0);
    expect(await page.evaluate(() => Reflect.get(window, "__workbenchXss"))).toBeUndefined();
    await expectLayout(page, "desktop loaded");
    await capture(page, testInfo, "workbench-loaded-desktop");

    await page.locator('.review-tabs [data-name="files"]').click();
    await expect(page).toHaveURL(/view=files/);
    await expect(
      page.getByText("from astrbot.api.event import filter", { exact: true }),
    ).toBeVisible();
    await page.locator('.review-tabs [data-name="diff"]').click();
    await expect(page).toHaveURL(/view=diff/);
    await expect(page.getByText("当前版本没有可用 diff", { exact: true })).toBeVisible();
    await page.locator('.review-tabs [data-name="comments"]').click();
    await expect(page).toHaveURL(/view=comments/);
    await expect(page.getByLabel("行级审查评论")).toBeVisible();
    await page.locator('.review-tabs [data-name="history"]').click();
    await expect(page).toHaveURL(/view=history/);
    await expect(page.getByText("暂无审查历史", { exact: true })).toBeVisible();

    await groups.nth(1).click();
    await expect(sidebar.getByRole("link", { name: /2\.1\.0/ })).toHaveAttribute(
      "href",
      /artifact=artifact-beta/,
    );
    await sidebar.getByRole("link", { name: /2\.1\.0/ }).click();
    await expect(page).toHaveURL(/artifact=artifact-beta/);
    await expect(page.getByText("2.1.0", { exact: true }).first()).toBeVisible();
    await expectLayout(page, "desktop selection");
    expect(problems).toEqual([]);
    await context.close();
  }

  {
    const { context, page, problems } = await createPage(
      browser,
      { width: 1_280, height: 900 },
      "empty",
      unknown,
    );
    await page.goto("/plugin-workbench", { waitUntil: "domcontentloaded" });
    await expect(page.getByText("暂无待人工审查的版本", { exact: true })).toBeVisible();
    await expectLayout(page, "desktop empty");
    await capture(page, testInfo, "workbench-empty-desktop");
    await page.getByRole("button", { name: "查看全部状态" }).click();
    await expect(page).toHaveURL(/status=all/);
    await page.reload();
    await expect(page.locator(".plugin-group__toggle")).toHaveCount(1);
    expect(problems).toEqual([]);
    await context.close();
  }

  {
    const { context, page, problems } = await createPage(
      browser,
      { width: 1_280, height: 900 },
      "error",
      unknown,
    );
    await page.goto("/plugin-workbench?artifact=artifact-alpha&view=files", {
      waitUntil: "domcontentloaded",
    });
    await expect(page.getByText("文件索引暂时不可用", { exact: true })).toBeVisible();
    await expectLayout(page, "desktop error");
    await capture(page, testInfo, "workbench-error-desktop");
    expect(problems).toEqual([]);
    await context.close();
  }

  {
    const { context, page, problems } = await createPage(
      browser,
      { width: 390, height: 844 },
      "loaded",
      unknown,
    );
    await page.goto("/plugin-workbench", { waitUntil: "domcontentloaded" });
    await expect(page.getByText("入口读取动态主机配置", { exact: false })).toBeVisible();
    await expectLayout(page, "mobile loaded");
    await capture(page, testInfo, "workbench-loaded-mobile");

    await page.getByRole("button", { name: "打开版本队列" }).click();
    const drawer = page.locator(".n-drawer");
    await expect(drawer).toBeVisible();
    await expect(drawer.getByLabel("筛选审查状态")).toBeVisible();
    await expect(drawer.getByLabel("筛选风险等级")).toBeVisible();
    await expect(drawer.getByRole("button", { name: /审查护栏/ })).toBeVisible();
    await expect(drawer.getByRole("button", { name: /Beta 工具集/ })).toBeVisible();
    await capture(page, testInfo, "workbench-drawer-mobile", false);
    await drawer.locator(".plugin-group__toggle").nth(1).click();
    await drawer.getByRole("link", { name: /2\.1\.0/ }).click();
    await expect(drawer).toBeHidden();
    await expect(page).toHaveURL(/artifact=artifact-beta/);
    await expect(page.getByRole("main").getByText("2.1.0", { exact: true }).first()).toBeVisible();
    await expectLayout(page, "mobile selection");
    expect(problems).toEqual([]);
    await context.close();
  }

  expect([...new Set(unknown)]).toEqual([]);
});

test("queue pagination and filters preserve historical evidence links", async ({ browser }) => {
  const alpha = artifact("artifact-alpha");
  const beta = {
    ...artifact("artifact-beta"),
    plugin_name: alpha.plugin_name,
    plugin_repo: "https://github.com/another/audit-guard",
  };
  const queue: QueueRecord[] = [
    { ...alpha, id: "candidate-first" },
    ...Array.from({ length: 20 }, (_, i) => ({
      ...alpha,
      id: i === 19 ? alpha.id : `candidate-${i}`,
      version: `1.4.${i + 1}`,
    })),
    { ...beta, id: "other-candidate" },
    ...Array.from({ length: 19 }, (_, i) => ({
      ...alpha,
      id: `extra-${i}`,
      plugin_id: `astrbot_plugin_extra_${i}`,
      plugin_name: `插件 ${i}`,
    })),
    { ...beta, review_status: "approved", publication_status: "publish_failed" },
  ];
  const unknown: string[] = [];
  const { context, page, problems } = await createPage(
    browser,
    { width: 1440, height: 900 },
    "loaded",
    unknown,
    queue,
  );
  const versions: string[] = [];
  page.on("request", (request) => {
    if (new URL(request.url()).pathname.endsWith("/versions")) versions.push(request.url());
  });
  try {
    await page.goto(
      "/plugin-workbench?artifact=artifact-beta&view=files&file=artifact-beta-main&diff=saved",
    );
    const sidebar = page.locator(".review-workspace__sidebar");
    const groups = sidebar.locator(".plugin-group__toggle");
    await expect(groups).toHaveCount(20);
    await expect(page.getByText("本页 20 个插件", { exact: true })).toBeVisible();
    expect(versions).toHaveLength(0);
    await expect(groups.nth(0)).toContainText("21 个匹配版本");
    await expect(groups.nth(1)).toContainText("another/audit-guard");
    await groups.nth(0).click();
    await expect(sidebar.getByRole("link")).toHaveCount(20);
    await sidebar.getByRole("button", { name: "下一页版本" }).click();
    await expect(sidebar.getByRole("link")).toHaveCount(1);
    await expect(sidebar.getByRole("link")).toContainText("1.4.20");
    await page.reload();
    await expect(groups.first()).toHaveAttribute("aria-expanded", "true");
    const version = sidebar.getByRole("link");
    await expect(version).toHaveCount(1);
    await expect(version).toContainText("1.4.20");
    const href = new URL((await version.getAttribute("href"))!, page.url());
    expect(Object.fromEntries(href.searchParams)).toMatchObject({
      artifact: alpha.id,
      group: alpha.plugin_id,
      version_page: "2",
    });
    const copy = await context.newPage();
    await installApi(copy, "loaded", unknown, queue);
    await copy.goto(href.href);
    const copied = copy.locator(".review-workspace__sidebar a[aria-current=true]");
    await expect(copied).toContainText("1.4.20");
    await expect(copy.locator('.queue-pager[aria-label="版本分页"]')).toContainText("第 2 页");
    await copy.close();
    await groups.nth(1).click();
    await expect(groups.nth(0)).toHaveAttribute("aria-expanded", "false");
    expect(new URL(page.url()).searchParams.has("version_page")).toBe(false);
    queue.find((item) => item.id === "extra-0")!.review_status = "approved";
    await sidebar.getByRole("button", { name: "下一页插件" }).click();
    await expect(page).toHaveURL(/page=2/);
    await page.reload();
    await expect(groups).toHaveCount(1);
    await expect(groups.first()).toContainText("插件 18");
    expect(new URL(page.url()).searchParams.get("after")).toBe("extra-17");
    await sidebar.getByRole("button", { name: "上一页插件" }).click();
    await expect(groups).toHaveCount(19);
    expect(new URL(page.url()).searchParams.get("before")).toBe("extra-18");
    await sidebar.getByRole("button", { name: "下一页插件" }).click();
    await expect(groups.first()).toContainText("插件 18");
    queue.find((item) => item.id === "extra-18")!.review_status = "approved";
    await page.reload();
    await expect(groups).toHaveCount(19);
    for (const key of ["after", "before", "page", "group", "version_page"]) {
      expect(new URL(page.url()).searchParams.has(key)).toBe(false);
    }
    await sidebar.getByLabel("筛选审查状态").click();
    await page.locator(".n-base-select-option").getByText("异常版本", { exact: true }).click();
    await expect(groups).toHaveCount(1);
    await expect(groups.first()).toContainText("another/audit-guard");
    const query = new URL(page.url()).searchParams;
    expect(Object.fromEntries(query)).toMatchObject({
      artifact: "artifact-beta",
      view: "files",
      file: "artifact-beta-main",
      diff: "saved",
      status: "exceptions",
    });
    expect(query.has("page")).toBe(false);
    expect(unknown).toEqual([]);
    expect(problems).toEqual([]);
  } finally {
    await context.close();
  }
});

test("admin collaborators retry identical ZIPs and see the maintenance delay", async ({
  browser,
}) => {
  const item = { ...artifact("artifact-alpha"), source_type: "upload", source_commit_sha: "" };
  const { context, page } = await createPage(
    browser,
    { width: 1440, height: 1000 },
    "loaded",
    [],
    [item],
  );
  await page.route("**/v1/me", (route) =>
    json(route, { id: "admin-1", role: "admin", username: "reviewer" }),
  );
  await page.route("**/v1/me/plugins", (route) =>
    json(route, {
      items: [],
      delegated_items: [{ id: item.plugin_id, name: item.plugin_id }],
    }),
  );
  const keys: string[] = [];
  await page.route("**/artifacts/upload", async (route) => {
    const request = route.request();
    const body = await new Response(new Uint8Array(request.postDataBuffer()!), {
      headers: { "content-type": request.headers()["content-type"]! },
    }).formData();
    const key = body.get("idempotency_key");
    if (typeof key !== "string") throw new Error("Missing ZIP idempotency key");
    keys.push(key);
    if (keys.length < 3) return route.abort("failed");
    return route.fulfill({
      status: 503,
      headers: { "Retry-After": "300", "Access-Control-Expose-Headers": "Retry-After" },
      json: { message: "审查服务维护中" },
    });
  });
  await page.goto("/plugin-workbench?artifact=artifact-alpha");
  await expect(page.getByText("协管权限", { exact: true })).toBeVisible();
  const submit = page.getByRole("button", { name: "上传新 ZIP 重审" });
  const sameFile = {
    name: "same.zip",
    mimeType: "application/zip",
    buffer: zipBytes("abc"),
  };
  const newFile = {
    name: "new.zip",
    mimeType: "application/zip",
    buffer: zipBytes("def"),
  };
  const input = page.getByLabel("选择新 ZIP 重审包");
  await input.setInputFiles(sameFile);
  await expect(submit).toBeEnabled();
  await submit.click();
  await expect(submit).toBeEnabled();
  await submit.click();
  await expect(submit).toBeEnabled();
  await input.setInputFiles(newFile);
  await expect(submit).toBeEnabled();
  await submit.click();
  await expect.poll(() => keys.length).toBe(3);
  await expect(page.getByText("审查服务维护中，请在 300 秒后重试").first()).toBeVisible();
  expect(keys).toHaveLength(3);
  expect(keys[0]).toMatch(/^[a-f0-9-]{36}$/);
  expect(keys[1]).toBe(keys[0]);
  expect(keys[2]).not.toBe(keys[0]);
  await context.close();
});

test("manual review remains usable when scan details fail", async ({ browser }, testInfo) => {
  const unknown: string[] = [];
  const queue = [artifact("artifact-alpha")];
  const { context, page } = await createPage(
    browser,
    { width: 1440, height: 1000 },
    "loaded",
    unknown,
    queue,
  );
  const commands: Record<string, unknown>[] = [];
  await page.route("**/v1/artifacts/artifact-alpha", (route) =>
    json(route, { detail: "扫描报告加载失败" }, 500),
  );
  await page.route("**/v1/admin/artifacts/artifact-alpha/review-action", (route) => {
    const command = route.request().postDataJSON();
    commands.push(command);
    if (command.action === "manual_approve") queue[0]!.review_status = "approved";
    return json(route, { artifact: queue[0] });
  });
  await page.goto("/plugin-workbench?artifact=artifact-alpha", { waitUntil: "domcontentloaded" });
  const input = page.getByRole("textbox", { name: "版本级审查意见" });
  await expect(input).toBeVisible();
  await input.fill("已核对提交源码及失败项，无需调整");
  await page.getByRole("button", { name: "仅发表评论", exact: true }).click();
  await expect.poll(() => commands.length).toBe(1);
  expect(commands[0].action).toBe("comment");
  await page
    .getByRole("checkbox", { name: "我已核对当前提交包与检查状态，确认执行所选操作" })
    .check();
  await page.getByRole("button", { name: "评论并人工放行", exact: true }).click();
  await expect.poll(() => commands.length).toBe(2);
  expect(commands[1]).toMatchObject({
    action: "manual_approve",
    confirmed: true,
    archive_sha256: "a".repeat(64),
  });
  await expect(page.getByText("本页 0 个插件", { exact: true })).toBeVisible();
  await expect(page).toHaveURL(/artifact=artifact-alpha/);
  await capture(page, testInfo, "workbench-manual-report-failed");
  expect(unknown).toEqual([]);
  await context.close();
});
