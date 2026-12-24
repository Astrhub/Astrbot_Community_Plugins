import {
  computed,
  onScopeDispose,
  readonly,
  shallowRef,
  toValue,
  watch,
  type MaybeRefOrGetter,
} from "vue";
import { isArtifactAccessError } from "@/stores/artifacts";
import { REVIEW_PROGRESS_ACTIVE_INTERVAL_MS } from "@/utils/artifacts";

export interface UseArtifactReviewProgressOptions {
  artifactId: MaybeRefOrGetter<string>;
  enabled?: MaybeRefOrGetter<boolean>;
  accountKey?: MaybeRefOrGetter<string>;
  activeIntervalMs?: number;
  getIntervalMs: (artifactId: string) => number | null | undefined;
  fetchProgress: (artifactId: string) => Promise<unknown>;
  clearProgress: (artifactId: string) => void;
}

function accessErrorMessage(status: number): string {
  if (status === 401) {
    return "登录状态已失效（401），已停止自动刷新并清除当前版本数据，请重新登录后重试。";
  }
  if (status === 403) {
    return "当前账号无权查看该版本（403），已停止自动刷新并清除当前版本数据。";
  }
  return "该版本不存在或已被移除（404），已停止自动刷新并清除当前版本数据。";
}

function transientErrorMessage(error: unknown): string {
  const reason =
    error instanceof TypeError
      ? "网络连接异常"
      : error instanceof Error && error.message
        ? error.message
        : "未知错误";
  return `审查进度更新失败：${reason}。已保留最近数据并自动重试，也可手动重试。`;
}

export function useArtifactReviewProgress(options: UseArtifactReviewProgressOptions) {
  const defaultActiveIntervalMs = options.activeIntervalMs ?? REVIEW_PROGRESS_ACTIVE_INTERVAL_MS;
  const progressError = shallowRef("");
  const progressFatal = shallowRef(false);

  let timer: ReturnType<typeof setTimeout> | null = null;
  let generation = 0;
  let disposed = false;
  let activeRun: {
    generation: number;
    artifactId: string;
    promise: Promise<void>;
  } | null = null;

  const targetId = computed(() => String(toValue(options.artifactId) || ""));
  const enabled = computed(() => toValue(options.enabled ?? true) !== false);

  function isVisible(): boolean {
    return typeof document === "undefined" || document.visibilityState !== "hidden";
  }

  function clearTimer(): void {
    if (timer !== null) {
      clearTimeout(timer);
      timer = null;
    }
  }

  function resolveDelay(artifactId: string): number | null {
    const value = options.getIntervalMs(artifactId);
    return value === undefined ? defaultActiveIntervalMs : value;
  }

  function scheduleNext(gen: number, artifactId: string): void {
    clearTimer();
    if (
      disposed ||
      gen !== generation ||
      !enabled.value ||
      !artifactId ||
      !isVisible() ||
      progressFatal.value
    ) {
      return;
    }
    const delay = resolveDelay(artifactId);
    if (delay === null) return;
    timer = setTimeout(() => {
      timer = null;
      void runOnce("auto");
    }, delay);
  }

  function applyError(error: unknown, artifactId: string): void {
    clearTimer();
    if (isArtifactAccessError(error)) {
      progressFatal.value = true;
      progressError.value = accessErrorMessage(error.status);
      options.clearProgress(artifactId);
      return;
    }
    progressFatal.value = false;
    progressError.value = transientErrorMessage(error);
  }

  function runOnce(mode: "auto" | "manual"): Promise<void> {
    const artifactId = targetId.value;
    const gen = generation;
    if (disposed || !enabled.value || !artifactId || !isVisible()) return Promise.resolve();
    if (mode === "auto" && (progressFatal.value || resolveDelay(artifactId) === null)) {
      return Promise.resolve();
    }
    if (activeRun && activeRun.generation === gen && activeRun.artifactId === artifactId) {
      return activeRun.promise;
    }
    clearTimer();

    let promise!: Promise<void>;
    promise = (async () => {
      try {
        await options.fetchProgress(artifactId);
        if (disposed || gen !== generation || artifactId !== targetId.value) return;
        progressError.value = "";
        progressFatal.value = false;
      } catch (error) {
        if (disposed || gen !== generation || artifactId !== targetId.value) return;
        applyError(error, artifactId);
      } finally {
        if (activeRun?.promise === promise) activeRun = null;
        if (!disposed && gen === generation && artifactId === targetId.value) {
          scheduleNext(gen, artifactId);
        }
      }
    })();
    activeRun = { generation: gen, artifactId, promise };
    return promise;
  }

  function refreshNow(): Promise<void> {
    clearTimer();
    progressError.value = "";
    progressFatal.value = false;
    return runOnce("manual");
  }

  function notifyError(error: unknown): void {
    const artifactId = targetId.value;
    if (disposed || !enabled.value || !artifactId) return;
    applyError(error, artifactId);
    scheduleNext(generation, artifactId);
  }

  const intervalMs = computed(() =>
    enabled.value && targetId.value ? resolveDelay(targetId.value) : null,
  );

  watch(
    [targetId, () => String(toValue(options.accountKey ?? "")), enabled],
    ([id, account, isEnabled], [, prevAccount, prevEnabled]) => {
      generation += 1;
      clearTimer();
      progressError.value = "";
      progressFatal.value = false;
      if (!isEnabled || !id || !isVisible()) return;
      if (account !== prevAccount || !prevEnabled) void runOnce("auto");
      else scheduleNext(generation, id);
    },
    { flush: "sync" },
  );

  watch(intervalMs, () => scheduleNext(generation, targetId.value));

  function onVisibilityChange(): void {
    if (disposed) return;
    clearTimer();
    if (
      !isVisible() ||
      !enabled.value ||
      !targetId.value ||
      progressFatal.value ||
      resolveDelay(targetId.value) === null
    ) {
      return;
    }
    void runOnce("auto");
  }

  if (typeof document !== "undefined") {
    document.addEventListener("visibilitychange", onVisibilityChange);
  }

  onScopeDispose(() => {
    disposed = true;
    generation += 1;
    clearTimer();
    if (typeof document !== "undefined") {
      document.removeEventListener("visibilitychange", onVisibilityChange);
    }
  });

  return {
    progressError: readonly(progressError),
    progressFatal: readonly(progressFatal),
    refreshNow,
    notifyError,
  };
}
