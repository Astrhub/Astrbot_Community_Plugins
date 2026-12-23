// @vitest-environment jsdom

import { mount } from "@vue/test-utils";
import { defineComponent, h, nextTick, ref } from "vue";
import { afterEach, beforeEach, describe, expect, it, vi } from "vite-plus/test";
import { ArtifactApiError } from "@/stores/artifacts";
import { useArtifactReviewProgress } from "./useArtifactReviewProgress";

function setupProgress() {
  const artifactId = ref("v1");
  const enabled = ref(true);
  const accountKey = ref("user-a:1");
  const interval = ref<number | null | undefined>(5000);
  const fetchProgress = vi.fn().mockResolvedValue({});
  const clearProgress = vi.fn();
  let api!: ReturnType<typeof useArtifactReviewProgress>;

  const Host = defineComponent({
    setup() {
      api = useArtifactReviewProgress({
        artifactId,
        enabled,
        accountKey,
        getIntervalMs: () => interval.value,
        fetchProgress,
        clearProgress,
      });
      return () => h("div");
    },
  });

  const wrapper = mount(Host);
  return {
    wrapper,
    api: () => api,
    artifactId,
    enabled,
    accountKey,
    interval,
    fetchProgress,
    clearProgress,
  };
}

beforeEach(() => {
  vi.useFakeTimers();
});

afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("useArtifactReviewProgress", () => {
  it("serializes 5s active polls, drops to manual low frequency, and stops at a final decision", async () => {
    const { wrapper, api, interval, fetchProgress } = setupProgress();
    try {
      const first = Promise.withResolvers<unknown>();
      fetchProgress.mockImplementationOnce(() => first.promise).mockResolvedValue({});

      const initialRun = api().refreshNow();
      void api().refreshNow();
      await vi.advanceTimersByTimeAsync(10_000);
      expect(fetchProgress).toHaveBeenCalledTimes(1);

      first.resolve({});
      await initialRun;
      await vi.advanceTimersByTimeAsync(0);
      expect(fetchProgress).toHaveBeenCalledTimes(1);

      await vi.advanceTimersByTimeAsync(4_999);
      expect(fetchProgress).toHaveBeenCalledTimes(1);
      await vi.advanceTimersByTimeAsync(1);
      await vi.advanceTimersByTimeAsync(0);
      expect(fetchProgress).toHaveBeenCalledTimes(2);

      interval.value = 30_000;
      await nextTick();
      await vi.advanceTimersByTimeAsync(5_000);
      expect(fetchProgress).toHaveBeenCalledTimes(2);
      await vi.advanceTimersByTimeAsync(25_000);
      await vi.advanceTimersByTimeAsync(0);
      expect(fetchProgress).toHaveBeenCalledTimes(3);

      interval.value = null;
      await nextTick();
      await vi.advanceTimersByTimeAsync(120_000);
      expect(fetchProgress).toHaveBeenCalledTimes(3);
    } finally {
      wrapper.unmount();
    }
  });

  it("pauses while hidden, refreshes immediately on return, and stops after unmount", async () => {
    const visibility = vi.spyOn(document, "visibilityState", "get").mockReturnValue("visible");
    const { wrapper, api, fetchProgress } = setupProgress();
    try {
      await api().refreshNow();
      expect(fetchProgress).toHaveBeenCalledTimes(1);

      visibility.mockReturnValue("hidden");
      document.dispatchEvent(new Event("visibilitychange"));
      await vi.advanceTimersByTimeAsync(20_000);
      expect(fetchProgress).toHaveBeenCalledTimes(1);

      visibility.mockReturnValue("visible");
      document.dispatchEvent(new Event("visibilitychange"));
      await vi.advanceTimersByTimeAsync(0);
      expect(fetchProgress).toHaveBeenCalledTimes(2);

      await vi.advanceTimersByTimeAsync(5_000);
      await vi.advanceTimersByTimeAsync(0);
      expect(fetchProgress).toHaveBeenCalledTimes(3);

      wrapper.unmount();
      visibility.mockReturnValue("hidden");
      document.dispatchEvent(new Event("visibilitychange"));
      visibility.mockReturnValue("visible");
      document.dispatchEvent(new Event("visibilitychange"));
      await vi.advanceTimersByTimeAsync(20_000);
      expect(fetchProgress).toHaveBeenCalledTimes(3);
    } finally {
      wrapper.unmount();
      visibility.mockRestore();
    }
  });

  it("ignores late success and late 403 responses from a previously selected version", async () => {
    const { wrapper, api, artifactId, fetchProgress, clearProgress } = setupProgress();
    try {
      const oldReject = Promise.withResolvers<unknown>();
      fetchProgress.mockImplementationOnce(() => oldReject.promise);

      const oldRun = api().refreshNow();
      artifactId.value = "v2";
      await nextTick();
      await api().refreshNow();

      oldReject.reject(new ArtifactApiError("旧版本拒绝", 403));
      await oldRun;
      await vi.advanceTimersByTimeAsync(0);
      expect(clearProgress).not.toHaveBeenCalled();
      expect(api().progressFatal.value).toBe(false);
      expect(api().progressError.value).toBe("");

      const lateResolve = Promise.withResolvers<unknown>();
      fetchProgress.mockImplementationOnce(() => lateResolve.promise);
      artifactId.value = "v3";
      await nextTick();
      const slowRun = api().refreshNow();
      expect(fetchProgress.mock.calls.at(-1)?.[0]).toBe("v3");

      artifactId.value = "v4";
      await nextTick();
      await api().refreshNow();
      lateResolve.resolve({ old: true });
      await slowRun;
      await vi.advanceTimersByTimeAsync(0);

      expect(clearProgress).not.toHaveBeenCalled();
      expect(api().progressFatal.value).toBe(false);
      expect(api().progressError.value).toBe("");
      await vi.advanceTimersByTimeAsync(5_000);
      await vi.advanceTimersByTimeAsync(0);
      expect(fetchProgress.mock.calls.at(-1)?.[0]).toBe("v4");
    } finally {
      wrapper.unmount();
    }
  });

  it("keeps data and retries automatically on transient network errors", async () => {
    const { wrapper, api, fetchProgress, clearProgress } = setupProgress();
    try {
      fetchProgress.mockRejectedValueOnce(new TypeError("Failed to fetch")).mockResolvedValue({});
      await api().refreshNow();
      expect(api().progressFatal.value).toBe(false);
      expect(api().progressError.value).toContain("网络连接异常");
      expect(api().progressError.value).toContain("已保留最近数据");
      expect(clearProgress).not.toHaveBeenCalled();

      await vi.advanceTimersByTimeAsync(5_000);
      await vi.advanceTimersByTimeAsync(0);
      expect(fetchProgress).toHaveBeenCalledTimes(2);
      expect(api().progressError.value).toBe("");

      api().notifyError(new Error("手动加载失败"));
      expect(api().progressError.value).toContain("手动加载失败");
      await vi.advanceTimersByTimeAsync(5_000);
      await vi.advanceTimersByTimeAsync(0);
      expect(fetchProgress).toHaveBeenCalledTimes(3);
      expect(api().progressError.value).toBe("");
    } finally {
      wrapper.unmount();
    }
  });

  it.each([401, 403, 404])(
    "stops polling and clears old context on %s until manual retry",
    async (status) => {
      const visibility = vi.spyOn(document, "visibilityState", "get").mockReturnValue("visible");
      const { wrapper, api, fetchProgress, clearProgress } = setupProgress();
      try {
        await api().refreshNow();
        expect(fetchProgress).toHaveBeenCalledTimes(1);

        fetchProgress.mockRejectedValueOnce(new ArtifactApiError("拒绝", status));
        await api().refreshNow();
        expect(api().progressFatal.value).toBe(true);
        expect(api().progressError.value).toContain(String(status));
        expect(clearProgress).toHaveBeenCalledTimes(1);
        expect(clearProgress).toHaveBeenCalledWith("v1");

        await vi.advanceTimersByTimeAsync(60_000);
        visibility.mockReturnValue("hidden");
        document.dispatchEvent(new Event("visibilitychange"));
        visibility.mockReturnValue("visible");
        document.dispatchEvent(new Event("visibilitychange"));
        await vi.advanceTimersByTimeAsync(0);
        expect(fetchProgress).toHaveBeenCalledTimes(2);
        expect(api().progressFatal.value).toBe(true);

        await api().refreshNow();
        expect(api().progressFatal.value).toBe(false);
        expect(api().progressError.value).toBe("");
        expect(fetchProgress).toHaveBeenCalledTimes(3);

        await vi.advanceTimersByTimeAsync(5_000);
        await vi.advanceTimersByTimeAsync(0);
        expect(fetchProgress).toHaveBeenCalledTimes(4);
      } finally {
        wrapper.unmount();
        visibility.mockRestore();
      }
    },
  );

  it("resets on account change and stops when disabled or policy target is empty", async () => {
    const { wrapper, accountKey, enabled, artifactId, fetchProgress } = setupProgress();
    try {
      accountKey.value = "user-b:2";
      await nextTick();
      await vi.advanceTimersByTimeAsync(0);
      expect(fetchProgress).toHaveBeenCalledTimes(1);

      enabled.value = false;
      await nextTick();
      await vi.advanceTimersByTimeAsync(60_000);
      expect(fetchProgress).toHaveBeenCalledTimes(1);

      enabled.value = true;
      await nextTick();
      await vi.advanceTimersByTimeAsync(0);
      expect(fetchProgress).toHaveBeenCalledTimes(2);

      artifactId.value = "";
      await nextTick();
      await vi.advanceTimersByTimeAsync(60_000);
      expect(fetchProgress).toHaveBeenCalledTimes(2);
    } finally {
      wrapper.unmount();
    }
  });

  it("does not poll on visibility return at a terminal state but allows manual refresh", async () => {
    const visibility = vi.spyOn(document, "visibilityState", "get").mockReturnValue("visible");
    const { wrapper, api, interval, fetchProgress } = setupProgress();
    try {
      interval.value = null;
      await api().refreshNow();
      expect(fetchProgress).toHaveBeenCalledTimes(1);

      visibility.mockReturnValue("hidden");
      document.dispatchEvent(new Event("visibilitychange"));
      visibility.mockReturnValue("visible");
      document.dispatchEvent(new Event("visibilitychange"));
      await vi.advanceTimersByTimeAsync(60_000);
      expect(fetchProgress).toHaveBeenCalledTimes(1);

      await api().refreshNow();
      expect(fetchProgress).toHaveBeenCalledTimes(2);
    } finally {
      wrapper.unmount();
      visibility.mockRestore();
    }
  });
});
