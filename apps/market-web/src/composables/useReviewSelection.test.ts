// @vitest-environment jsdom

import { reactive } from "vue";
import { afterEach, beforeEach, describe, expect, it, vi } from "vite-plus/test";
import { createRouter, createWebHistory } from "vue-router";
import type { LocationQuery, RouteLocationNormalizedLoaded, Router } from "vue-router";
import { buildReviewQuery, parseReviewSelection, useReviewSelection } from "./useReviewSelection";

describe("review workspace route selection", () => {
  it("restores a valid deep link and normalizes invalid values", () => {
    expect(
      parseReviewSelection({
        artifact: "artifact-1",
        view: "diff",
        file: "file-1",
        diff: "diff-1",
        hunk: "hunk-1",
        side: "base",
        line: "12",
        line_end: "18",
        status: "pending_review",
        risk: "critical",
      }),
    ).toEqual({
      artifactId: "artifact-1",
      view: "diff",
      fileId: "file-1",
      diffId: "diff-1",
      hunkId: "hunk-1",
      side: "base",
      lineStart: 12,
      lineEnd: 18,
      status: "pending_review",
      page: 1,
      after: "",
      before: "",
      groupId: "",
      versionPage: 1,
      risk: "critical",
    });

    const invalid = parseReviewSelection({
      view: "unsafe",
      side: "unknown",
      line: "-5",
      line_end: "abc",
      status: "missing",
      risk: "severe",
    });
    expect(invalid.view).toBe("summary");
    expect(invalid.side).toBe("current");
    expect(invalid.lineStart).toBeNull();
    expect(invalid.lineEnd).toBeNull();
    expect(invalid.status).toBe("");
    expect(invalid.risk).toBe("");
    expect(parseReviewSelection({ view: "health" }).view).toBe("health");
    expect(parseReviewSelection({ view: "policy" }).view).toBe("health");
  });

  it("restores queue filters and pages without changing the selected version or evidence", async () => {
    const evidence = {
      artifact: "historical",
      view: "files",
      file: "config",
      diff: "change",
      line: "12",
    };
    const router = createRouter({
      history: createWebHistory(),
      routes: [{ path: "/plugin-workbench", component: {} }],
    });
    try {
      await router.push({
        path: "/plugin-workbench",
        query: {
          ...evidence,
          status: "all",
          page: "3",
          before: "v61",
          group: "astrbot_plugin_demo",
          version_page: "2",
        },
      });
      const state = () => useReviewSelection(router.currentRoute.value, router);
      expect(state().selection.value).toMatchObject({ status: "all", page: 3 });
      await state().setQueueFilters({ status: "exceptions", risk: "high" });
      const filtered = { ...evidence, status: "exceptions", risk: "high" };
      expect(router.currentRoute.value.query).toEqual(filtered);
      await state().setQueuePage(2);
      expect(router.currentRoute.value.query).toEqual({ ...filtered, page: "2" });
      expect(parseReviewSelection({ page: "-3" }).page).toBe(1);
    } finally {
      router.options.history.destroy();
    }
  });

  it("merges query state and removes cleared selections", () => {
    const query = buildReviewQuery(
      { artifact: "old", status: "approved", file: "file-old" },
      { artifact: "new", status: "", file: "", view: "summary" },
    );

    expect(query).toMatchObject({ artifact: "new", view: "summary" });
    expect(query.status).toBeUndefined();
    expect(query.file).toBeUndefined();
  });

  it("writes line selection through router.replace without keeping selection in a store", async () => {
    const route = reactive({
      query: { artifact: "artifact-1", view: "diff" } as LocationQuery,
    }) as unknown as RouteLocationNormalizedLoaded;
    const replace = vi.fn(async ({ query }: { query: LocationQuery }) => {
      route.query = query;
    });
    const router = { replace } as unknown as Router;
    const state = useReviewSelection(route, router);

    await state.selectLine({
      fileId: "file-current",
      diffId: "diff-1",
      hunkId: "hunk-1",
      side: "current",
      lineStart: 24,
      lineEnd: 26,
    });

    expect(replace).toHaveBeenCalledWith({
      query: expect.objectContaining({
        artifact: "artifact-1",
        view: "diff",
        file: "file-current",
        diff: "diff-1",
        hunk: "hunk-1",
        side: "current",
        line: "24",
        line_end: "26",
      }),
    });
    expect(state.selection.value.lineStart).toBe(24);
  });
});

describe("workbench header return", () => {
  let router: Router;

  beforeEach(() => {
    window.history.replaceState(null, "", "/");
    router = createRouter({
      history: createWebHistory(),
      routes: [
        { path: "/", name: "Home", component: {} },
        { path: "/plugin-workbench", name: "PluginWorkbench", component: {} },
        { path: "/admin/plugins", name: "AdminPlugins", redirect: { name: "PluginWorkbench" } },
        { path: "/:pathMatch(.*)*", name: "NotFound", component: {} },
      ],
    });
  });

  afterEach(() => router.options.history.destroy());

  it("restores the original entry and query after changing workbench tabs", async () => {
    const source = "/?q=calendar&page=3";
    await router.push(source);
    const { position } = router.options.history.state;
    await router.push("/plugin-workbench?artifact=demo");
    const review = useReviewSelection(router.currentRoute.value, router);
    await review.setView("files");

    const returned = new Promise<string>((resolve) => {
      router.afterEach((to) => resolve(to.fullPath));
    });
    await review.goBack();
    expect(await returned).toBe(source);
    expect(router.options.history.state.position).toBe(position);
  });

  it.each([
    null,
    "https://outside.example/",
    "//outside.example/",
    "/\\outside.example/",
    "/unknown-page",
    "/plugin-workbench?view=summary",
    "/admin/plugins",
    "/?login=required&redirect=%2Fplugin-workbench%3Fartifact%3Ddemo",
  ])("replaces the current entry with the market when back is %s", async (back) => {
    await router.push({ path: "/plugin-workbench", state: back === null ? undefined : { back } });
    const { position } = router.options.history.state;
    const review = useReviewSelection(router.currentRoute.value, router);
    await review.setView("history");
    await review.goBack();

    expect(router.currentRoute.value.fullPath).toBe("/");
    expect(router.options.history.state.position).toBe(position);
  });
});
