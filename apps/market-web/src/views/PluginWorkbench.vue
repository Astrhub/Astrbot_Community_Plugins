<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, shallowRef, watch } from "vue";
import { storeToRefs } from "pinia";
import { useRoute, useRouter } from "vue-router";
import { NTabPane, NTabs, useMessage } from "naive-ui";
import ArtifactSubmissionPanel from "@/components/workbench/ArtifactSubmissionPanel.vue";
import AuthorRereviewPanel from "@/components/workbench/AuthorRereviewPanel.vue";
import PluginReviewHeader from "@/components/workbench/PluginReviewHeader.vue";
import PluginReviewSidebar from "@/components/workbench/PluginReviewSidebar.vue";
import PluginReviewWorkspace from "@/components/workbench/PluginReviewWorkspace.vue";
import ReviewCommentThread from "@/components/workbench/ReviewCommentThread.vue";
import ReviewDecisionPanel from "@/components/workbench/ReviewDecisionPanel.vue";
import ReviewManualPanel from "@/components/workbench/ReviewManualPanel.vue";
import ReviewDiffViewer from "@/components/workbench/ReviewDiffViewer.vue";
import ReviewFileBrowser from "@/components/workbench/ReviewFileBrowser.vue";
import ReviewHistoryTimeline from "@/components/workbench/ReviewHistoryTimeline.vue";
import ReviewPolicyPanel from "@/components/workbench/ReviewPolicyPanel.vue";
import ReviewSummaryPanel from "@/components/workbench/ReviewSummaryPanel.vue";
import {
  useReviewSelection,
  type ReviewSelection,
  type ReviewSelectionPatch,
} from "@/composables/useReviewSelection";
import { useArtifactReviewProgress } from "@/composables/useArtifactReviewProgress";
import { resolveArtifactReviewProgress } from "@/utils/artifacts";
import { ArtifactReceiptError, isArtifactAccessError, useArtifactStore } from "@/stores/artifacts";
import {
  useReviewWorkspaceStore,
  WorkspaceApiError,
  WorkspaceReceiptError,
} from "@/stores/reviewWorkspace";
import { usePluginStore } from "@/stores/plugins";
import { useSiteStore } from "@/stores/site";
import { resolveMaxPluginTags } from "@/schemas/site";
import { useAuthStore } from "@/stores/auth";
import { useReviewPolicyStore } from "@/stores/reviewPolicy";
import type { Plugin } from "@/types";
import type {
  ArtifactFinding,
  ArtifactQueueStatus,
  ArtifactRiskLevel,
  AuthorRereviewResult,
  ReviewAnchor,
  ReviewCommentCreateInput,
  ReviewCommentSide,
  ReviewPolicyDocument,
  ReviewWorkspaceView,
} from "@/types/artifacts";

const route = useRoute();
const router = useRouter();
const message = useMessage();
const pluginStore = usePluginStore();
const authStore = useAuthStore();
const artifactStore = useArtifactStore();
const workspaceStore = useReviewWorkspaceStore();
const policyStore = useReviewPolicyStore();
const reviewRoute = useReviewSelection(route, router);

const { currentUser } = storeToRefs(authStore);
const {
  items,
  groups,
  detail,
  loadingList,
  loadingDetail,
  submitting,
  deciding,
  reviewContext,
  contextError,
  loadingContext,
  selectedArtifact,
} = storeToRefs(artifactStore);
const {
  activeArtifactId,
  files,
  fileContent,
  diffs,
  diffContent,
  comments,
  historyItems,
  historyHasMore,
  historyLoaded,
  historyNeedsRefresh,
  loadingFiles,
  loadingFileContent,
  loadingDiffs,
  loadingDiffContent,
  loadingComments,
  loadingHistory,
  mutating,
  filesError,
  fileContentError,
  diffsError,
  diffContentError,
  commentsError,
  historyError,
} = storeToRefs(workspaceStore);
const {
  policies,
  operations: policyOperations,
  lastDiff: policyDiff,
  activePolicy,
  loading: loadingPolicy,
  mutating: mutatingPolicy,
  error: policyError,
} = storeToRefs(policyStore);

const myPlugins = shallowRef<Plugin[]>([]);
const managedPluginIds = computed(() => myPlugins.value.map((plugin) => String(plugin.id)));
const siteStore = useSiteStore();
const maxPluginTags = computed(() => resolveMaxPluginTags(siteStore.siteConfig.market));
const uploadFailure = shallowRef<{ pluginId: string; error: unknown } | null>(null);
const initialized = shallowRef(false);
let disposed = false;
let selectedLoadSeq = 0;
const drawerOpen = shallowRef(false);
const submissionSection = shallowRef<HTMLElement | null>(null);

const selection = reviewRoute.selection;
const selectedId = computed(() => selection.value.artifactId);
const isAdmin = computed(() =>
  ["core_admin", "admin"].includes(String(currentUser.value?.role || "")),
);
const isCoreAdmin = computed(() => String(currentUser.value?.role || "") === "core_admin");
const currentNickname = computed(
  () =>
    String(
      currentUser.value?.public_username ||
        currentUser.value?.github_login ||
        currentUser.value?.username ||
        currentUser.value?.internal_username ||
        "",
    ) || "当前用户",
);
const policyMode = computed(() => selection.value.view === "policy");
const queueStatus = computed(() => selection.value.status || "pending_review");
const expandedGroup = computed(() =>
  groups.value?.items.find((group) => group.plugin_id === selection.value.groupId),
);
const versionPage = computed(() => {
  if (!expandedGroup.value || !groups.value) return 1;
  const last = Math.ceil(expandedGroup.value.version_count / groups.value.limit);
  return Math.min(selection.value.versionPage, last);
});
const authorStatus = computed(() => {
  const status = selection.value.status;
  return status === "all" || status === "exceptions" ? "" : status;
});
const visibleItems = computed(() =>
  items.value.filter(
    (item) =>
      (!authorStatus.value || item.review_status === authorStatus.value) &&
      (!selection.value.risk || item.risk_level === selection.value.risk),
  ),
);

const {
  progressError: reviewProgressError,
  progressFatal: reviewProgressFatal,
  refreshNow: refreshReviewProgress,
  notifyError: notifyReviewProgressError,
} = useArtifactReviewProgress({
  artifactId: () =>
    !initialized.value || policyMode.value || !currentUser.value ? "" : selectedId.value,
  enabled: () => Boolean(currentUser.value),
  accountKey: () => `${currentUser.value?.id ?? ""}:${authStore.authEpoch}`,
  getIntervalMs: (artifactId) => {
    const current = detail.value;
    if (!current || current.artifact.id !== artifactId) return undefined;
    return resolveArtifactReviewProgress(current.artifact, current.external_review).pollIntervalMs;
  },
  fetchProgress: (artifactId) => artifactStore.loadDetail(artifactId, { silent: true }),
  clearProgress: () => {
    artifactStore.clearDetail();
    workspaceStore.resetForArtifact("");
  },
});

const commandBusy = computed(
  () =>
    deciding.value ||
    mutating.value ||
    loadingContext.value ||
    selectedArtifact.value?.id !== selectedId.value,
);
const selectedRereviewPlugin = computed(() => {
  const artifact = selectedArtifact.value;
  if (!artifact) return null;
  return myPlugins.value.find((plugin) => String(plugin.id) === String(artifact.plugin_id)) || null;
});
const supersedesArtifact = computed(() => {
  const artifact = detail.value?.artifact;
  return !isAdmin.value && artifact?.review_status === "changes_requested" ? artifact : null;
});
const canCreateComments = computed(() => {
  if (!isAdmin.value || !selectedArtifact.value) return false;
  return !["changes_requested", "approved", "rejected", "withdrawn"].includes(
    selectedArtifact.value.review_status,
  );
});
const selectedAnchor = computed<ReviewAnchor | null>(() => {
  const state = selection.value;
  if (!state.fileId || !state.lineStart) return null;
  const selectedDiff = diffs.value?.items.find((item) => item.id === state.diffId);
  const selectedFile = files.value?.items.find((item) => item.id === state.fileId);
  const filePath = selectedDiff
    ? state.side === "base"
      ? selectedDiff.base_path || selectedDiff.path
      : selectedDiff.path
    : selectedFile?.path || "受限文件";
  return {
    fileId: state.fileId,
    filePath,
    side: state.side,
    lineStart: state.lineStart,
    lineEnd: state.lineEnd || state.lineStart,
    ...(state.diffId && state.hunkId ? { diffId: state.diffId, hunkId: state.hunkId } : {}),
  };
});

async function refreshList({ selectFirst = true }: { selectFirst?: boolean } = {}): Promise<void> {
  if (disposed || !currentUser.value || policyMode.value) return;
  const epoch = authStore.authEpoch;
  try {
    if (isAdmin.value) {
      const { risk, page, after, before } = selection.value;
      const filters = { status: queueStatus.value, risk };
      if (page > 1 && !after && !before) {
        const anchor = await artifactStore.legacyGroupAnchor(filters, page);
        if (
          anchor === null ||
          disposed ||
          epoch !== authStore.authEpoch ||
          !isAdmin.value ||
          policyMode.value
        ) {
          return;
        }
        if (anchor) await reviewRoute.replace({ after: anchor, before: "" });
        else await reviewRoute.setQueuePage(1);
        return;
      }
      await artifactStore.loadGroups(filters, page, { after, before });
      return;
    }
    await artifactStore.loadMine();
    if (disposed || epoch !== authStore.authEpoch || !currentUser.value || policyMode.value) return;
    const firstId = visibleItems.value[0]?.id;
    if (selectFirst && firstId && initialized.value && !policyMode.value && !selectedId.value) {
      await reviewRoute.replace({ artifact: firstId });
    }
  } catch (error) {
    if (!disposed && epoch === authStore.authEpoch) {
      message.error(errorMessage(error, "版本列表加载失败"));
    }
  }
}

function syncQueueUrl(): void {
  const result = groups.value;
  if (!result || !initialized.value || !isAdmin.value || policyMode.value) return;
  const state = selection.value;
  if (!result.items.length && (state.page > 1 || state.after || state.before)) {
    void reviewRoute.setQueuePage(1);
    return;
  }
  const page = Math.ceil(result.offset / result.limit) + 1;
  const patch: ReviewSelectionPatch = {
    page: page > 1 ? page : undefined,
    after: state.after || undefined,
    before: state.before || undefined,
    group: expandedGroup.value?.plugin_id,
    version_page: versionPage.value > 1 ? versionPage.value : undefined,
  };
  if (!selectedId.value && result.items[0]) patch.artifact = result.items[0].first_artifact_id;
  const corrections = Object.entries(patch).filter(
    ([key, value]) => route.query[key] !== (value == null ? undefined : String(value)),
  );
  if (corrections.length) void reviewRoute.replace(Object.fromEntries(corrections));
}

let emptyVersionPage: { pluginId: string; page: number } | null = null;
async function refreshVersions(): Promise<void> {
  const group = expandedGroup.value;
  if (!group) {
    emptyVersionPage = null;
    artifactStore.closeGroup();
    return;
  }
  const page = versionPage.value;
  const versions = await artifactStore.loadGroupVersions(group.plugin_id, page);
  if (!versions || disposed || group !== expandedGroup.value || page !== versionPage.value) return;
  if (versions.items.length) {
    emptyVersionPage = null;
    return;
  }
  if (emptyVersionPage?.pluginId === group.plugin_id && emptyVersionPage.page === page) return;
  emptyVersionPage = { pluginId: group.plugin_id, page };
  await refreshList();
}

function changeQueuePage(page: number): void {
  const items = groups.value?.items;
  if (!items?.length) return;
  const boundary =
    page > selection.value.page
      ? { after: items[items.length - 1]!.first_artifact_id }
      : { before: items[0]!.first_artifact_id };
  void reviewRoute.setQueuePage(page, boundary);
}

async function refreshAll({ progress = true }: { progress?: boolean } = {}): Promise<void> {
  if (selection.value.view === "policy" && isAdmin.value) {
    await loadPolicyWorkspace();
    return;
  }
  const tasks: Promise<unknown>[] = [refreshList()];
  if (progress) tasks.push(refreshReviewProgress());
  if (selectedId.value) tasks.push(loadSelected(selectedId.value));
  await Promise.all(tasks);
}

async function selectArtifact(artifactId: string): Promise<void> {
  drawerOpen.value = false;
  if (!isAdmin.value || artifactId !== selectedId.value) await reviewRoute.setArtifact(artifactId);
}

async function loadSelected(artifactId: string): Promise<void> {
  const seq = ++selectedLoadSeq;
  if (!artifactId) {
    artifactStore.clearDetail();
    workspaceStore.resetForArtifact("");
    return;
  }
  workspaceStore.resetForArtifact(artifactId);
  const results = await Promise.allSettled([
    artifactStore.loadDetail(artifactId),
    artifactStore.loadContext(artifactId),
    workspaceStore.loadFiles(artifactId),
    workspaceStore.loadDiffs(artifactId),
    workspaceStore.loadComments(artifactId),
  ]);
  if (
    seq !== selectedLoadSeq ||
    disposed ||
    !initialized.value ||
    !currentUser.value ||
    policyMode.value ||
    selectedId.value !== artifactId
  ) {
    return;
  }
  const accessFailure = results
    .slice(0, 2)
    .find((result) => result.status === "rejected" && isArtifactAccessError(result.reason));
  if (accessFailure?.status === "rejected") {
    notifyReviewProgressError(accessFailure.reason);
    return;
  }
  if (results[0]?.status === "rejected") {
    const reason = results[0].reason;
    notifyReviewProgressError(reason);
    message.error(errorMessage(reason, "审查详情加载失败"));
  }
  await ensureViewData();
}

async function retryReviewProgress(): Promise<void> {
  const artifactId = selectedId.value;
  await refreshReviewProgress();
  if (
    !artifactId ||
    disposed ||
    policyMode.value ||
    selectedId.value !== artifactId ||
    reviewProgressFatal.value ||
    reviewProgressError.value
  ) {
    return;
  }
  const seq = ++selectedLoadSeq;
  const tasks: Promise<unknown>[] = [];
  if (reviewContext.value?.artifact.id !== artifactId) {
    tasks.push(artifactStore.loadContext(artifactId));
  }
  if (activeArtifactId.value !== artifactId) {
    tasks.push(
      workspaceStore.loadFiles(artifactId),
      workspaceStore.loadDiffs(artifactId),
      workspaceStore.loadComments(artifactId),
    );
  }
  const results = await Promise.allSettled(tasks);
  if (seq !== selectedLoadSeq || disposed || selectedId.value !== artifactId) return;
  const failure = results.find((result) => result.status === "rejected");
  if (failure?.status === "rejected") {
    if (isArtifactAccessError(failure.reason)) notifyReviewProgressError(failure.reason);
    return;
  }
  await ensureViewData();
}

const evidenceFields = [
  "view",
  "fileId",
  "diffId",
  "hunkId",
  "side",
  "lineStart",
  "lineEnd",
] as const;

function stillViewing(state: ReviewSelection): boolean {
  const current = selection.value;
  return (
    !disposed &&
    current.artifactId === state.artifactId &&
    evidenceFields.every((field) => current[field] === state[field])
  );
}

async function ensureViewData(): Promise<void> {
  const state = selection.value;
  if (state.view === "policy") {
    if (isAdmin.value) await loadPolicyWorkspace();
    return;
  }
  const artifactId = state.artifactId;
  if (!artifactId || activeArtifactId.value !== artifactId) return;
  try {
    if (state.view === "files") {
      const page = files.value || (await workspaceStore.loadFiles(artifactId));
      if (!stillViewing(state)) return;
      const selected = page?.items.find((item) => item.id === state.fileId);
      if (!state.fileId && page?.items[0]) {
        await reviewRoute.selectFile(page.items[0].id);
        return;
      }
      if (state.fileId && !selected) return;
      if (selected?.content_available) {
        const startLine = state.lineStart ? Math.floor((state.lineStart - 1) / 200) * 200 + 1 : 1;
        await workspaceStore.loadFileContent(artifactId, selected.id, { startLine });
      }
    }
    if (state.view === "diff") {
      const page = diffs.value || (await workspaceStore.loadDiffs(artifactId));
      if (!stillViewing(state)) return;
      if (!state.diffId && page?.items[0]) {
        await selectDiff(page.items[0].id);
        return;
      }
      if (state.diffId && page?.items.some((item) => item.id === state.diffId)) {
        await workspaceStore.loadDiffContent(artifactId, state.diffId, state.hunkId);
      }
    }
    if (state.view === "comments" && !comments.value) {
      await workspaceStore.loadComments(artifactId);
    }
    if (
      state.view === "history" &&
      !loadingHistory.value &&
      (!historyLoaded.value || historyNeedsRefresh.value)
    ) {
      await workspaceStore.loadHistory(artifactId, { reset: true });
    }
  } catch {
    // Component error panels expose bounded read failures without duplicate toasts.
  }
}

async function loadPolicyWorkspace(): Promise<void> {
  try {
    await policyStore.load(isCoreAdmin.value);
  } catch (error) {
    message.error(errorMessage(error, "策略工作台加载失败"));
  }
}

function changeStatus(status: ArtifactQueueStatus | ""): void {
  if (isAdmin.value) void reviewRoute.setQueueFilters({ status });
  else if (status !== "all" && status !== "exceptions") void reviewRoute.setStatus(status);
}

function changeRisk(risk: ArtifactRiskLevel | ""): void {
  void reviewRoute.setQueueFilters({ risk });
}

function changeView(view: string | number): void {
  void reviewRoute.setView(String(view) as ReviewWorkspaceView);
}

function selectFile(fileId: string): void {
  void reviewRoute.selectFile(fileId);
}

function selectFileLine(payload: { fileId: string; lineStart: number; lineEnd: number }): void {
  void reviewRoute.selectLine({ ...payload, side: "current" });
}

function selectDiff(diffId: string): Promise<void> {
  const diff = diffs.value?.items.find((item) => item.id === diffId);
  const side: ReviewCommentSide = diff?.current_file_id ? "current" : "base";
  return reviewRoute.replace({
    view: "diff",
    diff: diffId,
    side,
    file: side === "current" ? diff?.current_file_id || "" : diff?.base_file_id || "",
    hunk: "",
    line: undefined,
    line_end: undefined,
  });
}

function changeDiffSide(side: ReviewCommentSide): void {
  const diff = diffs.value?.items.find((item) => item.id === selection.value.diffId);
  const fileId = side === "base" ? diff?.base_file_id : diff?.current_file_id;
  void reviewRoute.replace({
    side,
    file: fileId || "",
    hunk: "",
    line: undefined,
    line_end: undefined,
  });
}

function selectDiffLine(payload: {
  fileId: string;
  side: ReviewCommentSide;
  lineStart: number;
  lineEnd: number;
  diffId: string;
  hunkId: string;
}): void {
  void reviewRoute.selectLine(payload);
}

async function openFinding(finding: ArtifactFinding): Promise<void> {
  const artifactId = selectedId.value;
  if (!artifactId || !finding.file_path) return;
  const page = files.value || (await workspaceStore.loadFiles(artifactId).catch(() => null));
  if (disposed || selectedId.value !== artifactId) return;
  const file = page?.items.find((item) => item.path === finding.file_path);
  if (!file) {
    message.warning("该 finding 的文件不在当前受限文件页中");
    return;
  }
  await reviewRoute.selectFile(
    file.id,
    finding.line_start || undefined,
    finding.line_end || finding.line_start || undefined,
  );
}

function loadFilePage(offset: number): void {
  if (selectedId.value) void workspaceStore.loadFiles(selectedId.value, { offset });
}

function loadContentPage(payload: { fileId: string; startLine: number }): void {
  if (selectedId.value) {
    void workspaceStore.loadFileContent(selectedId.value, payload.fileId, {
      startLine: payload.startLine,
    });
  }
}

function loadDiffPage(offset: number): void {
  if (selectedId.value) void workspaceStore.loadDiffs(selectedId.value, { offset });
}

function loadCommentPage(offset: number): void {
  if (selectedId.value) void workspaceStore.loadComments(selectedId.value, { offset });
}

function isCurrentArtifact(artifactId: string): boolean {
  return !disposed && selectedId.value === artifactId && activeArtifactId.value === artifactId;
}

async function retryHistory(): Promise<void> {
  const artifactId = selectedId.value;
  if (!artifactId || !isCurrentArtifact(artifactId) || loadingHistory.value) return;
  await workspaceStore
    .loadHistory(artifactId, { reset: !historyLoaded.value || historyNeedsRefresh.value })
    .catch(() => null);
}

async function runCommentMutation(
  action: () => Promise<unknown>,
  successMessage: string,
): Promise<void> {
  const artifactId = selectedId.value;
  if (!artifactId) return;
  try {
    await action();
    message.success(successMessage);
    if (selectedId.value !== artifactId) return;
    if (historyLoaded.value) {
      await workspaceStore.loadHistory(artifactId, { reset: true }).catch(() => null);
    }
  } catch (error) {
    if (error instanceof WorkspaceReceiptError) {
      message.warning(error.message);
      if (isCurrentArtifact(artifactId)) {
        const refreshHistory = historyLoaded.value;
        await Promise.allSettled([
          workspaceStore.loadComments(artifactId, comments.value ?? undefined),
          refreshHistory ? workspaceStore.loadHistory(artifactId, { reset: true }) : undefined,
        ]);
      }
      return;
    }
    if (error instanceof WorkspaceApiError && error.status === 409) {
      message.warning(error.message);
      if (isCurrentArtifact(artifactId)) {
        await workspaceStore
          .loadComments(artifactId, comments.value ?? undefined)
          .catch(() => null);
      }
      return;
    }
    message.error(errorMessage(error, "评论操作失败"));
  }
}

function createComment(input: ReviewCommentCreateInput): void {
  if (!selectedId.value) return;
  void runCommentMutation(
    () => workspaceStore.createComment(selectedId.value, input),
    "行级审查评论已发布",
  );
}

function replyComment(payload: { threadId: string; version: number; body: string }): void {
  void runCommentMutation(
    () =>
      workspaceStore.replyComment(
        selectedId.value,
        payload.threadId,
        payload.version,
        payload.body,
      ),
    "回复已保存",
  );
}

function addressComment(payload: { threadId: string; version: number; body: string }): void {
  void runCommentMutation(
    () =>
      workspaceStore.addressComment(
        selectedId.value,
        payload.threadId,
        payload.version,
        payload.body,
      ),
    "已标记为作者已处理",
  );
}

function editComment(payload: { threadId: string; version: number; body: string }): void {
  void runCommentMutation(
    () =>
      workspaceStore.editComment(selectedId.value, payload.threadId, payload.version, payload.body),
    "评论已更新",
  );
}

function resolveComment(payload: { threadId: string; version: number }): void {
  void runCommentMutation(
    () => workspaceStore.resolveComment(selectedId.value, payload.threadId, payload.version),
    "线程已解决",
  );
}

function reopenComment(payload: { threadId: string; version: number }): void {
  void runCommentMutation(
    () => workspaceStore.reopenComment(selectedId.value, payload.threadId, payload.version),
    "线程已重新打开",
  );
}

async function submitUpload(payload: {
  pluginId: string;
  file: File;
  supersedesArtifactId: string;
}): Promise<void> {
  const epoch = authStore.authEpoch;
  uploadFailure.value = null;
  try {
    const artifact = await artifactStore.submitUpload(
      payload.pluginId,
      payload.file,
      payload.supersedesArtifactId,
    );
    if (disposed || epoch !== authStore.authEpoch) return;
    message.success(
      payload.supersedesArtifactId ? "修订版已创建并进入隔离队列" : "插件包已进入隔离队列",
    );
    await refreshList();
    if (!disposed) await reviewRoute.setArtifact(artifact.id);
  } catch (error) {
    if (disposed || epoch !== authStore.authEpoch) return;
    uploadFailure.value = { pluginId: payload.pluginId, error };
    if (error instanceof ArtifactReceiptError) {
      message.warning(error.message);
      await refreshList({ selectFirst: false });
      return;
    }
    message.error(errorMessage(error, "插件包上传失败"));
  }
}

async function submitGithub(payload: {
  pluginId: string;
  sourceRef: string;
  supersedesArtifactId: string;
}): Promise<void> {
  try {
    const artifact = await artifactStore.submitGithub(
      payload.pluginId,
      payload.sourceRef,
      payload.supersedesArtifactId,
    );
    message.success(
      payload.supersedesArtifactId
        ? "修订版 commit 已固定并进入隔离队列"
        : "GitHub commit 已固定并进入隔离队列",
    );
    await refreshList();
    if (!disposed) await reviewRoute.setArtifact(artifact.id);
  } catch (error) {
    if (error instanceof ArtifactReceiptError) {
      message.warning(error.message);
      await refreshList({ selectFirst: false });
      return;
    }
    message.error(errorMessage(error, "GitHub 版本提交失败"));
  }
}

async function refreshAfterDecision(
  artifactId: string,
  { detail = true }: { detail?: boolean } = {},
): Promise<void> {
  const epoch = authStore.authEpoch;
  await refreshList();
  if (epoch !== authStore.authEpoch || disposed || !artifactId || selectedId.value !== artifactId) {
    return;
  }
  await Promise.allSettled([
    detail ? artifactStore.loadDetail(artifactId, { fresh: true }) : Promise.resolve(),
    artifactStore.loadContext(artifactId, { fresh: true }),
    workspaceStore.loadComments(artifactId),
    workspaceStore.loadHistory(artifactId, { reset: true }),
  ]);
}

async function afterAuthorRereview(result: AuthorRereviewResult): Promise<void> {
  if (disposed || selectedId.value !== result.previous_artifact_id) return;
  if (selectedId.value === result.artifact_id) {
    await refreshAfterDecision(result.artifact_id);
    return;
  }
  await reviewRoute.setArtifact(result.artifact_id);
  await refreshList();
}

async function manualReviewAction(payload: {
  action: "comment" | "manual_approve" | "retry_review";
  reason: string;
}): Promise<void> {
  const artifact = selectedArtifact.value;
  if (!artifact || artifact.id !== selectedId.value || commandBusy.value) return;
  try {
    await artifactStore.reviewAction(artifact, payload.action, payload.reason);
    message.success(
      payload.action === "manual_approve"
        ? "已记录人工意见并批准，正在排队发布"
        : payload.action === "retry_review"
          ? "已保留历史记录并重新排队审查"
          : "版本评论已保存",
    );
    await refreshAfterDecision(artifact.id);
  } catch (error) {
    message.error(errorMessage(error, "审查操作失败"));
  }
}

async function migrateArtifactPolicy(payload: {
  targetPolicyId: string;
  reason: string;
}): Promise<void> {
  const artifact = selectedArtifact.value;
  if (!artifact || artifact.id !== selectedId.value || commandBusy.value || !isCoreAdmin.value) {
    return;
  }
  try {
    await artifactStore.migrateArtifactPolicy(artifact.id, payload);
    message.success("已迁移至当前生效策略，可重新触发审查");
    await refreshAfterDecision(artifact.id);
  } catch (error) {
    message.error(errorMessage(error, "策略迁移失败"));
  }
}

async function reject(reason: string): Promise<void> {
  const artifactId = selectedId.value;
  if (!artifactId || commandBusy.value) return;
  try {
    await artifactStore.reject(artifactId, reason);
    message.success("版本已拒绝，不会提供 CDN 下载链接");
    await refreshAfterDecision(artifactId, { detail: false });
  } catch (error) {
    message.error(errorMessage(error, "拒绝失败"));
  }
}

async function requestChanges(reason: string): Promise<void> {
  const artifactId = selectedId.value;
  if (!artifactId || commandBusy.value) return;
  try {
    await artifactStore.requestChanges(artifactId, reason);
    message.success("已要求作者修改，该版本不会发布 CDN 包");
    await refreshAfterDecision(artifactId, { detail: false });
  } catch (error) {
    message.error(errorMessage(error, "要求修改失败"));
  }
}

async function retryPublish(): Promise<void> {
  const artifactId = selectedId.value;
  if (!artifactId) return;
  try {
    await artifactStore.retryPublish(artifactId);
    message.success("已重新加入发布队列");
    await refreshAfterDecision(artifactId, { detail: false });
  } catch (error) {
    message.error(errorMessage(error, "重试发布失败"));
  }
}

async function revoke(
  artifactId: string,
  target: "current" | "historical",
  reason: string,
): Promise<void> {
  if (artifactId !== selectedId.value || commandBusy.value) return;
  try {
    await artifactStore.revokeRelease(artifactId, target, reason);
    message.success(target === "current" ? "当前 CDN 版本正在撤回" : "历史 CDN 包正在撤回");
    await refreshAfterDecision(artifactId);
  } catch (error) {
    message.error(errorMessage(error, "撤回失败"));
  }
}

async function stableRisk(payload: {
  findingId: string;
  expectedVersion: number;
  reason: string;
  confirmAffectsCurrentRelease: boolean;
}): Promise<void> {
  const artifactId = selectedId.value;
  if (!artifactId) return;
  try {
    await workspaceStore.requestStableRisk(
      artifactId,
      payload.findingId,
      payload.expectedVersion,
      payload.reason,
      payload.confirmAffectsCurrentRelease,
    );
    message.success("稳定版本已先移出插件源，CDN 对象正在撤回");
    await refreshAfterDecision(artifactId);
  } catch (error) {
    message.error(errorMessage(error, "稳定版本风险处置失败"));
  }
}

async function createPolicy(input: {
  version: string;
  policy: ReviewPolicyDocument;
  reason: string;
  basePolicyId?: string;
}): Promise<void> {
  try {
    await policyStore.createDraft(input);
    message.success("策略草稿已创建");
    await policyStore.load(true);
  } catch (error) {
    message.error(errorMessage(error, "策略草稿创建失败"));
  }
}

async function validatePolicy(input: { policyId: string; reason: string }): Promise<void> {
  try {
    const policy = await policyStore.validatePolicy(input.policyId, input.reason);
    if (policy.validation_summary.valid) message.success("策略校验通过");
    else message.warning("策略校验未通过");
    await policyStore.load(true);
  } catch (error) {
    message.error(errorMessage(error, "策略校验失败"));
  }
}

async function transitionPolicy(
  action: "activate" | "retire" | "rollback",
  input: { policyId: string; reason: string },
): Promise<void> {
  try {
    await policyStore.transitionPolicy(input.policyId, action, input.reason);
    message.success(
      { activate: "策略已激活", retire: "策略已退役", rollback: "策略已回滚" }[action],
    );
    await policyStore.load(true);
  } catch (error) {
    message.error(errorMessage(error, "策略状态变更失败"));
  }
}

async function focusResubmission(): Promise<void> {
  await reviewRoute.setView("summary");
  await nextTick();
  submissionSection.value?.scrollIntoView({ behavior: "smooth", block: "start" });
}

function errorMessage(error: unknown, fallback: string): string {
  return error instanceof Error && error.message ? error.message : fallback;
}

watch(
  [
    isCoreAdmin,
    () => detail.value?.artifact.id,
    () =>
      detail.value?.policy_compatible === false ||
      detail.value?.external_review?.policy_compatible === false,
  ],
  ([coreAdmin, artifactId, incompatible]) => {
    if (
      initialized.value &&
      coreAdmin &&
      artifactId &&
      incompatible &&
      !activePolicy.value &&
      !loadingPolicy.value
    ) {
      void policyStore.load(true).catch(() => null);
    }
  },
);
watch(
  [policyMode, selectedId],
  ([policy, artifactId], [prevPolicy]) => {
    if (policy !== prevPolicy) {
      selectedLoadSeq += 1;
      artifactStore.clearDetail();
      artifactStore.resetQueue();
      workspaceStore.resetForArtifact("");
    }
    if (initialized.value) void loadSelected(policy ? "" : artifactId);
  },
  { flush: "sync" },
);
watch(
  [
    () => selection.value.status,
    () => selection.value.risk,
    () => selection.value.after,
    () => selection.value.before,
    () => (selection.value.after || selection.value.before ? 0 : selection.value.page),
    isAdmin,
    policyMode,
  ],
  () => {
    if (!initialized.value || policyMode.value) return;
    void refreshList();
  },
);
watch(
  [
    groups,
    ...["page", "after", "before", "group", "version_page"].map((key) => () => route.query[key]),
  ],
  syncQueueUrl,
);
watch([expandedGroup, versionPage], refreshVersions);
watch(
  evidenceFields.map((field) => () => selection.value[field]),
  () => {
    if (
      initialized.value &&
      (selection.value.view === "policy" || activeArtifactId.value === selectedId.value)
    ) {
      void ensureViewData();
    }
  },
);

async function loadManagedPlugins(): Promise<void> {
  const epoch = authStore.authEpoch;
  const userId = currentUser.value?.id;
  try {
    const owned = await pluginStore.loadMyPlugins();
    if (disposed || epoch !== authStore.authEpoch || userId !== currentUser.value?.id) return;
    const seen = new Set(owned.map((item) => String(item.id)));
    myPlugins.value = [
      ...owned,
      ...pluginStore.myDelegatedPlugins.filter((item) => !seen.has(String(item.id))),
    ];
  } catch (error) {
    if (!disposed && epoch === authStore.authEpoch && userId === currentUser.value?.id) {
      message.error(errorMessage(error, "加载协管插件失败"));
    }
  }
}

watch(
  [() => currentUser.value?.id, () => authStore.authEpoch],
  () => {
    myPlugins.value = [];
    uploadFailure.value = null;
    selectedLoadSeq += 1;
    workspaceStore.resetForArtifact("");
  },
  { flush: "sync" },
);
watch([() => currentUser.value?.id, () => authStore.authEpoch], () => {
  if (!initialized.value || !currentUser.value) return;
  void loadManagedPlugins();
  void refreshList();
  if (!policyMode.value && selectedId.value) void loadSelected(selectedId.value);
});

onMounted(async () => {
  await authStore.loadCurrentUser();
  if (disposed || !currentUser.value) return;
  if (selection.value.view === "policy" && !isAdmin.value) {
    await reviewRoute.setView("summary");
    if (disposed) return;
  }
  await loadManagedPlugins();
  if (disposed || !currentUser.value) return;
  initialized.value = true;
  await refreshAll({ progress: false });
});

onBeforeUnmount(() => {
  disposed = true;
  initialized.value = false;
  selectedLoadSeq += 1;
  myPlugins.value = [];
  artifactStore.clearDetail();
  artifactStore.resetQueue();
  workspaceStore.resetForArtifact("");
});
</script>

<template>
  <PluginReviewWorkspace
    v-model:drawer-open="drawerOpen"
    :active-view="selection.view"
    :policy-mode="selection.view === 'policy'"
  >
    <template #header>
      <PluginReviewHeader
        :is-admin="isAdmin"
        :item-count="isAdmin ? (groups?.items.length ?? null) : visibleItems.length"
        :refreshing="loadingList || loadingDetail || loadingPolicy"
        :artifact="selectedArtifact?.id === selectedId ? selectedArtifact : null"
        :policy-mode="selection.view === 'policy'"
        @back="reviewRoute.goBack"
        @refresh="refreshAll"
      />
    </template>

    <template #sidebar>
      <PluginReviewSidebar
        :artifacts="visibleItems"
        :selected-id="selectedId"
        :status-filter="isAdmin ? queueStatus : authorStatus"
        :page="selection.page"
        :group-id="selection.groupId"
        :version-page="versionPage"
        :risk-filter="selection.risk"
        :loading="loadingList"
        :is-admin="isAdmin"
        @select="selectArtifact"
        @status-change="changeStatus"
        @risk-change="changeRisk"
        @change-page="changeQueuePage"
        @change-group="reviewRoute.setQueueGroup"
        @retry-versions="refreshVersions"
        @retry="refreshList"
      />
    </template>

    <template v-if="selection.view === 'summary' && (!isAdmin || myPlugins.length)" #submission>
      <div ref="submissionSection">
        <ArtifactSubmissionPanel
          :plugins="myPlugins"
          :max-plugin-tags="maxPluginTags"
          :upload-failure="uploadFailure"
          :submitting="submitting"
          :supersedes-artifact="supersedesArtifact"
          @upload="submitUpload"
          @github="submitGithub"
        />
      </div>
    </template>

    <NTabs
      class="review-tabs"
      type="line"
      :value="selection.view"
      :animated="false"
      @update:value="changeView"
    >
      <NTabPane name="summary" tab="摘要">
        <ReviewSummaryPanel
          :detail="detail"
          :loading="loadingDetail"
          :progress-error="reviewProgressError"
          :progress-fatal="reviewProgressFatal"
          @open-finding="openFinding"
          @retry-progress="retryReviewProgress"
        />
      </NTabPane>
      <NTabPane name="files" tab="文件">
        <ReviewFileBrowser
          :files="files"
          :content="fileContent"
          :selected-file-id="selection.fileId"
          :selected-line-start="selection.lineStart"
          :selected-line-end="selection.lineEnd"
          :loading-files="loadingFiles"
          :loading-content="loadingFileContent"
          :files-error="filesError"
          :content-error="fileContentError"
          @select-file="selectFile"
          @select-line="selectFileLine"
          @files-page="loadFilePage"
          @content-page="loadContentPage"
        />
      </NTabPane>
      <NTabPane name="diff" tab="Diff">
        <ReviewDiffViewer
          :diffs="diffs"
          :content="diffContent"
          :selected-diff-id="selection.diffId"
          :selected-side="selection.side"
          :selected-hunk-id="selection.hunkId"
          :selected-line-start="selection.lineStart"
          :selected-line-end="selection.lineEnd"
          :loading-diffs="loadingDiffs"
          :loading-content="loadingDiffContent"
          :diffs-error="diffsError"
          :content-error="diffContentError"
          @select-diff="selectDiff"
          @side-change="changeDiffSide"
          @select-line="selectDiffLine"
          @diffs-page="loadDiffPage"
        />
      </NTabPane>
      <NTabPane name="comments" tab="评论" />
      <NTabPane name="history" tab="历史">
        <ReviewHistoryTimeline
          :items="historyItems"
          :loading="loadingHistory"
          :has-more="historyHasMore"
          :error="historyError"
          @load-more="workspaceStore.loadHistory(selectedId)"
          @retry="retryHistory"
        />
      </NTabPane>
      <NTabPane v-if="isAdmin" name="policy" tab="策略">
        <ReviewPolicyPanel
          :policies="policies"
          :operations="policyOperations"
          :last-diff="policyDiff"
          :loading="loadingPolicy"
          :busy="mutatingPolicy"
          :is-core-admin="isCoreAdmin"
          :error="policyError"
          @refresh="loadPolicyWorkspace"
          @create="createPolicy"
          @validate="validatePolicy"
          @activate="transitionPolicy('activate', $event)"
          @retire="transitionPolicy('retire', $event)"
          @rollback="transitionPolicy('rollback', $event)"
        />
      </NTabPane>
    </NTabs>

    <template v-if="selection.view !== 'policy'" #thread>
      <AuthorRereviewPanel
        :artifact="selectedArtifact?.id === selectedId ? selectedArtifact : null"
        :plugin="selectedRereviewPlugin"
        :max-plugin-tags="maxPluginTags"
        :user-id="currentUser?.id"
        :managed-plugin-ids="managedPluginIds"
        :busy="commandBusy"
        @completed="afterAuthorRereview"
      />
      <ReviewManualPanel
        :artifact="selectedArtifact?.id === selectedId ? selectedArtifact : null"
        :decisions="reviewContext?.decisions || []"
        :external-review="
          detail?.artifact.id === selectedId ? (detail?.external_review ?? null) : null
        "
        :policy-compatible="
          detail?.artifact.id === selectedId
            ? (detail?.policy_compatible ?? detail?.external_review?.policy_compatible ?? true)
            : true
        "
        :incompatible-stages="
          detail?.artifact.id === selectedId
            ? detail?.incompatible_stages?.length
              ? detail.incompatible_stages
              : detail?.external_review?.incompatible_stages || []
            : []
        "
        :is-admin="isAdmin"
        :is-core-admin="isCoreAdmin"
        :active-policy="activePolicy"
        :busy="commandBusy"
        :error="contextError"
        @action="manualReviewAction"
        @migrate-policy="migrateArtifactPolicy"
        @refresh="refreshAll"
      />
      <ReviewCommentThread
        :comments="comments"
        :anchor="selectedAnchor"
        :is-admin="isAdmin"
        :current-nickname="currentNickname"
        :can-create="canCreateComments"
        :loading="loadingComments"
        :busy="mutating"
        :error="commentsError"
        @create="createComment"
        @reply="replyComment"
        @address="addressComment"
        @edit="editComment"
        @resolve="resolveComment"
        @reopen="reopenComment"
        @page="loadCommentPage"
      />
    </template>

    <template v-if="selection.view !== 'policy'" #decision>
      <ReviewDecisionPanel
        :key="selectedId"
        :artifact="selectedArtifact?.id === selectedId ? selectedArtifact : null"
        :findings="detail?.findings || []"
        :is-admin="isAdmin"
        :busy="commandBusy"
        @reject="reject"
        @request-changes="requestChanges"
        @retry-publish="retryPublish"
        @revoke="revoke"
        @stable-risk="stableRisk"
        @resubmit="focusResubmission"
      />
    </template>
  </PluginReviewWorkspace>
</template>

<style scoped>
.review-tabs {
  min-width: 0;
}

.review-tabs :deep(.n-tabs-nav) {
  padding: 0 4px;
  background: color-mix(in srgb, var(--card-color) 96%, transparent);
}

.review-tabs :deep(.n-tab-pane) {
  padding-top: 14px;
}

@media (max-width: 860px) {
  .review-tabs :deep(.n-tabs-nav) {
    overflow-x: auto;
  }
}
</style>
