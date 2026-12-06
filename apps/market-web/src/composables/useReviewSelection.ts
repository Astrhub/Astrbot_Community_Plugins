import { computed } from "vue";
import type {
  LocationQuery,
  LocationQueryRaw,
  Router,
  RouteLocationNormalizedLoaded,
} from "vue-router";
import type {
  ArtifactQueueStatus,
  ArtifactReviewStatus,
  ArtifactRiskLevel,
  ReviewCommentSide,
  ReviewWorkspaceView,
} from "@/types/artifacts";

const VIEWS = new Set<ReviewWorkspaceView>([
  "summary",
  "files",
  "diff",
  "comments",
  "history",
  "policy",
]);
const SIDES = new Set<ReviewCommentSide>(["base", "current"]);
const STATUSES = new Set<ArtifactQueueStatus>([
  "all",
  "exceptions",
  "quarantined",
  "prechecking",
  "scanning",
  "pending_review",
  "changes_requested",
  "approved",
  "rejected",
  "withdrawn",
  "processing_failed",
]);
const RISKS = new Set<ArtifactRiskLevel>(["none", "low", "medium", "high", "critical"]);

export interface ReviewSelection {
  artifactId: string;
  view: ReviewWorkspaceView;
  fileId: string;
  diffId: string;
  hunkId: string;
  side: ReviewCommentSide;
  lineStart: number | null;
  lineEnd: number | null;
  status: ArtifactQueueStatus | "";
  page: number;
  risk: ArtifactRiskLevel | "";
}

export interface ReviewSelectionPatch {
  artifact?: string;
  view?: ReviewWorkspaceView;
  file?: string;
  diff?: string;
  hunk?: string;
  side?: ReviewCommentSide;
  line?: number;
  line_end?: number;
  status?: ArtifactQueueStatus | "";
  page?: number;
  risk?: ArtifactRiskLevel | "";
}

function stringValue(value: LocationQuery[string]): string {
  return typeof value === "string" ? value.trim() : "";
}

function positiveInteger(value: LocationQuery[string]): number | null {
  const raw = stringValue(value);
  if (!/^\d+$/.test(raw)) return null;
  const parsed = Number(raw);
  return Number.isSafeInteger(parsed) && parsed >= 1 ? parsed : null;
}

export function parseReviewSelection(query: LocationQuery): ReviewSelection {
  const view = stringValue(query.view) as ReviewWorkspaceView;
  const side = stringValue(query.side) as ReviewCommentSide;
  const status = stringValue(query.status) as ArtifactQueueStatus;
  const risk = stringValue(query.risk) as ArtifactRiskLevel;
  const lineStart = positiveInteger(query.line);
  const rawLineEnd = positiveInteger(query.line_end);
  return {
    artifactId: stringValue(query.artifact),
    view: VIEWS.has(view) ? view : "summary",
    fileId: stringValue(query.file),
    diffId: stringValue(query.diff),
    hunkId: stringValue(query.hunk),
    side: SIDES.has(side) ? side : "current",
    lineStart,
    lineEnd: rawLineEnd && lineStart ? Math.max(lineStart, rawLineEnd) : lineStart,
    status: STATUSES.has(status) ? status : "",
    page: positiveInteger(query.page) ?? 1,
    risk: RISKS.has(risk) ? risk : "",
  };
}

export function buildReviewQuery(
  current: LocationQuery,
  patch: ReviewSelectionPatch,
): LocationQueryRaw {
  const query: LocationQueryRaw = { ...current };
  for (const [key, value] of Object.entries(patch)) {
    query[key] = value === "" || value == null ? undefined : String(value);
  }
  return query;
}

export function reviewArtifactLocation(route: RouteLocationNormalizedLoaded, artifactId: string) {
  const query = buildReviewQuery(route.query, {
    artifact: artifactId,
    view: "summary",
    file: "",
    diff: "",
    hunk: "",
    side: "current",
    line: undefined,
    line_end: undefined,
  });
  return { name: "PluginWorkbench", query, hash: route.hash };
}

export function useReviewSelection(route: RouteLocationNormalizedLoaded, router: Router) {
  const selection = computed(() => parseReviewSelection(route.query));

  function resolveLocalPage(path: unknown) {
    return typeof path === "string" && /^\/(?![/\\])/.test(path) ? router.resolve(path) : null;
  }

  function goBack() {
    let target = resolveLocalPage(router.options.history.state.back);
    if (target?.name === "Home" && target.query.login === "required" && target.query.redirect) {
      target = resolveLocalPage(target.query.redirect);
    }
    if (
      !target?.matched.length ||
      target.name === "NotFound" ||
      target.name === "PluginWorkbench" ||
      target.name === "AdminPlugins"
    ) {
      return router.replace("/");
    }
    router.back();
  }

  async function replace(patch: ReviewSelectionPatch): Promise<void> {
    await router.replace({ query: buildReviewQuery(route.query, patch) });
  }

  async function setArtifact(artifactId: string): Promise<void> {
    await router.replace(reviewArtifactLocation(route, artifactId));
  }

  function setView(view: ReviewWorkspaceView): Promise<void> {
    return replace({ view });
  }

  function setStatus(status: ArtifactReviewStatus | ""): Promise<void> {
    return replace({
      status,
      artifact: "",
      view: "summary",
      file: "",
      diff: "",
      hunk: "",
      line: undefined,
      line_end: undefined,
    });
  }

  function setQueueFilters(filters: Pick<ReviewSelectionPatch, "status" | "risk">): Promise<void> {
    return replace({ ...filters, page: undefined });
  }

  function setQueuePage(page: number): Promise<void> {
    return replace({ page: page > 1 ? page : undefined });
  }

  function selectFile(fileId: string, lineStart?: number, lineEnd?: number): Promise<void> {
    return replace({
      view: "files",
      file: fileId,
      diff: "",
      hunk: "",
      side: "current",
      line: lineStart,
      line_end: lineEnd,
    });
  }

  function selectDiff(diffId: string): Promise<void> {
    return replace({
      view: "diff",
      diff: diffId,
      hunk: "",
      line: undefined,
      line_end: undefined,
    });
  }

  function selectLine(input: {
    fileId: string;
    side: ReviewCommentSide;
    lineStart: number;
    lineEnd?: number;
    diffId?: string;
    hunkId?: string;
  }): Promise<void> {
    return replace({
      file: input.fileId,
      side: input.side,
      line: input.lineStart,
      line_end: input.lineEnd ?? input.lineStart,
      diff: input.diffId ?? "",
      hunk: input.hunkId ?? "",
    });
  }

  return {
    selection,
    goBack,
    replace,
    setArtifact,
    setView,
    setStatus,
    setQueueFilters,
    setQueuePage,
    selectFile,
    selectDiff,
    selectLine,
  };
}
