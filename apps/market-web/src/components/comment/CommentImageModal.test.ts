// @vitest-environment jsdom
import { flushPromises, mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";
import { afterEach, beforeEach, describe, expect, it, vi } from "vite-plus/test";
import CommentImageModal from "./CommentImageModal.vue";
import { usePluginStore } from "@/stores/plugins";
import { COMMENT_IMAGE_MAX_BYTES } from "@/utils/commentMarkdown";

function queryBody<T extends Element>(selector: string): T {
  const el = document.body.querySelector<T>(selector);
  if (!el) {
    throw new Error(`Missing element in document.body: ${selector}`);
  }
  return el;
}

async function setInputValue(testId: string, value: string): Promise<void> {
  const input = queryBody<HTMLInputElement>(`[data-testid="${testId}"] input`);
  input.value = value;
  input.dispatchEvent(new Event("input", { bubbles: true }));
  await flushPromises();
}

async function pickFile(file: File): Promise<void> {
  const input = queryBody<HTMLInputElement>('[data-testid="image-file-input"]');
  Object.defineProperty(input, "files", { configurable: true, value: [file] });
  input.dispatchEvent(new Event("change"));
  await flushPromises();
}

describe("CommentImageModal", () => {
  let wrapper: ReturnType<typeof mount> | null = null;

  beforeEach(() => {
    setActivePinia(createPinia());
  });

  afterEach(() => {
    wrapper?.unmount();
    wrapper = null;
    vi.restoreAllMocks();
  });

  it("enforces 5 MB size limit, validates descriptive alt, uploads image, and emits markdown", async () => {
    const store = usePluginStore();
    const uploadSpy = vi.spyOn(store, "uploadCommentImage").mockResolvedValue({
      url: "/v1/storage/public/stobj_comment_1",
      content_type: "image/webp",
      size_bytes: 1024,
      sha256: "abc123",
      width: 400,
      height: 300,
    });

    wrapper = mount(CommentImageModal, {
      props: { show: true },
      attachTo: document.body,
    });
    await flushPromises();

    const oversized = new File([new Uint8Array(COMMENT_IMAGE_MAX_BYTES + 1)], "huge.png", {
      type: "image/png",
    });
    await pickFile(oversized);
    expect(queryBody('[data-testid="image-error"]').textContent).toContain("5 MB");
    expect(document.body.querySelector('[data-testid="image-preview-card"]')).toBeNull();
    expect(uploadSpy).not.toHaveBeenCalled();

    const validFile = new File(["png"], "config.png", { type: "image/png" });
    await pickFile(validFile);
    expect(queryBody('[data-testid="image-preview-card"]').textContent).toContain("config.png");

    await setInputValue("image-alt-input", "截图");
    queryBody<HTMLButtonElement>('[data-testid="image-confirm"]').click();
    await flushPromises();
    expect(queryBody('[data-testid="image-error"]').textContent).toContain("描述性图片说明");
    expect(uploadSpy).not.toHaveBeenCalled();

    await setInputValue("image-alt-input", "插件面板运行截图");
    queryBody<HTMLButtonElement>('[data-testid="image-confirm"]').click();
    await flushPromises();

    expect(uploadSpy).toHaveBeenCalledWith(validFile);
    expect(wrapper.emitted("insert")).toEqual([
      ["![插件面板运行截图](/v1/storage/public/stobj_comment_1)"],
    ]);
    expect(wrapper.emitted("update:show")).toEqual([[false]]);
  });

  it("supports external HTTPS image insertion after alt validation", async () => {
    wrapper = mount(CommentImageModal, {
      props: { show: true },
      attachTo: document.body,
    });
    await flushPromises();

    const tabs = Array.from(document.body.querySelectorAll<HTMLElement>(".n-tabs-tab"));
    const urlTab = tabs.find((tab) => tab.textContent?.includes("外链地址"));
    expect(urlTab).toBeDefined();
    urlTab!.click();
    await flushPromises();

    await setInputValue("image-url-input", "http://insecure.example.com/a.png");
    await setInputValue("image-alt-input", "插件日志效果截图");
    queryBody<HTMLButtonElement>('[data-testid="image-confirm"]').click();
    await flushPromises();
    expect(queryBody('[data-testid="image-error"]').textContent).toContain("HTTPS");
    expect(wrapper.emitted("insert")).toBeUndefined();

    await setInputValue("image-url-input", "https://cdn.example.com/demo(1).png");
    queryBody<HTMLButtonElement>('[data-testid="image-confirm"]').click();
    await flushPromises();

    expect(wrapper.emitted("insert")).toEqual([
      ["![插件日志效果截图](https://cdn.example.com/demo%281%29.png)"],
    ]);
    expect(wrapper.emitted("update:show")).toEqual([[false]]);
  });
});
