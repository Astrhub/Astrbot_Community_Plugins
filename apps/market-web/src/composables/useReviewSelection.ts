import { computed } from "vue";
import type {
  LocationQuery,
  LocationQueryRaw,
  Router,
  RouteLocationNormalizedLoaded,
} from "vue-router";
import type {
  ArtifactGroupBoundary,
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
  "health",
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
  after: string;
  before: string;
  groupId: string;
  versionPage: number;
  risk: ArtifactRiskLevel | "";
}

export interface ReviewSelectionPatch extends ArtifactGroupBoundary {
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
  group?: string;
  version_page?: number;
  risk?: ArtifactRiskLevel | "";
}

function stringValue(value: LocationQuery[string]): string {
  return typeof value === "string" ? value.trim() : "";
}

function groupBoundary(value: LocationQuery[string]): string {
  const id = stringValue(value);
  return id.length <= 128 && !id.includes("\0") ? id : "";
}

function positiveInteger(value: LocationQuery[string]): number | null {
  const raw = stringValue(value);
  if (!/^\d+$/.test(raw)) return null;
  const parsed = Number(raw);
  return Number.isSafeInteger(parsed) && parsed >= 1 ? parsed : null;
}

export function parseReviewSelection(query: LocationQuery): ReviewSelection {
  const view = stringValue(query.view) as ReviewWorkspaceView;
  const normalizedView = view === ("policy" as ReviewWorkspaceView) ? "health" : view;
  const side = stringValue(query.side) as ReviewCommentSide;
  const status = stringValue(query.status) as ArtifactQueueStatus;
  const risk = stringValue(query.risk) as ArtifactRiskLevel;
  const lineStart = positiveInteger(query.line);
  const rawLineEnd = positiveInteger(query.line_end);
  const after = groupBoundary(query.after);
  const before = groupBoundary(query.before);
  return {
    artifactId: stringValue(query.artifact),
    view: VIEWS.has(normalizedView) ? normalizedView : "summary",
    fileId: stringValue(query.file),
    diffId: stringValue(query.diff),
    hunkId: stringValue(query.hunk),
    side: SIDES.has(side) ? side : "current",
    lineStart,
    lineEnd: rawLineEnd && lineStart ? Math.max(lineStart, rawLineEnd) : lineStart,
    status: STATUSES.has(status) ? status : "",
    page: positiveInteger(query.page) ?? 1,
    after: before ? "" : after,
    before: after ? "" : before,
    groupId: stringValue(query.group),
    versionPage: positiveInteger(query.version_page) ?? 1,
    risk: RISKS.has(risk) ? risk : "",
  };
}

export function buildReviewQuery(
  current: LocationQueryRaw,
  patch: ReviewSelectionPatch,
): LocationQueryRaw {
  const query: LocationQueryRaw = { ...current };
  for (const [key, value] of Object.entries(patch)) {
    query[key] = value === "" || value == null ? undefined : String(value);
  }
  return query;
}

function artifactPatch(artifactId: string): ReviewSelectionPatch {
  return {
    artifact: artifactId,
    view: "summary",
    file: "",
    diff: "",
    hunk: "",
    side: "current",
    line: undefined,
    line_end: undefined,
  };
}

export function reviewArtifactLocation(route: RouteLocationNormalizedLoaded, artifactId: string) {
  const query = buildReviewQuery(route.query, artifactPatch(artifactId));
  return { name: "PluginWorkbench", query, hash: route.hash };
}

export function useReviewSelection(route: RouteLocationNormalizedLoaded, router: Router) {
  const selection = computed(() => parseReviewSelection(route.query));
  let pending: { base: LocationQuery; query: LocationQueryRaw } | undefined;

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

  async function replace(patch: ReviewSelectionPatch, hash?: string): Promise<void> {
    const base = route.query;
    const query = buildReviewQuery(pending?.base === base ? pending.query : base, patch);
    pending = { base, query };
    try {
      await router.replace(hash ? { query, hash } : { query });
    } finally {
      if (pending?.query === query) pending = undefined;
    }
  }

  function setArtifact(artifactId: string): Promise<void> {
    return replace(artifactPatch(artifactId), route.hash);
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

  const firstQueuePage = {
    page: undefined,
    after: "",
    before: "",
    group: "",
    version_page: undefined,
  };

  function setQueueFilters(filters: Pick<ReviewSelectionPatch, "status" | "risk">): Promise<void> {
    return replace({ ...firstQueuePage, ...filters });
  }

  function setQueuePage(page: number, boundary: ArtifactGroupBoundary = {}): Promise<void> {
    return replace({ ...firstQueuePage, page: page > 1 ? page : undefined, ...boundary });
  }

  function setQueueGroup(group: string, page = 1): Promise<void> {
    return replace({ group, version_page: group && page > 1 ? page : undefined });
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
    setQueueGroup,
    selectFile,
    selectDiff,
    selectLine,
  };
}
