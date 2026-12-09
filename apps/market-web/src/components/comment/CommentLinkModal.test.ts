// @vitest-environment jsdom
import { flushPromises, mount } from "@vue/test-utils";
import { afterEach, describe, expect, it } from "vite-plus/test";
import CommentLinkModal from "./CommentLinkModal.vue";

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

describe("CommentLinkModal", () => {
  let wrapper: ReturnType<typeof mount> | null = null;

  afterEach(() => {
    wrapper?.unmount();
    wrapper = null;
  });

  it("validates label and URL safety, prefills selected text, and emits markdown link", async () => {
    wrapper = mount(CommentLinkModal, {
      props: { show: true, initialText: "使用手册" },
      attachTo: document.body,
    });
    await flushPromises();

    expect(queryBody<HTMLInputElement>('[data-testid="link-label-input"] input').value).toBe(
      "使用手册",
    );

    await setInputValue("link-label-input", "");
    queryBody<HTMLButtonElement>('[data-testid="link-confirm"]').click();
    await flushPromises();
    expect(queryBody('[data-testid="link-error"]').textContent).toContain("展示信息");
    expect(wrapper.emitted("insert")).toBeUndefined();

    await setInputValue("link-label-input", "使用文档");
    await setInputValue("link-url-input", "javascript:alert(1)");
    queryBody<HTMLButtonElement>('[data-testid="link-confirm"]').click();
    await flushPromises();
    expect(queryBody('[data-testid="link-error"]').textContent).toContain("有效");
    expect(wrapper.emitted("insert")).toBeUndefined();

    await setInputValue("link-url-input", "https://docs.example.com/a(1)");
    queryBody<HTMLButtonElement>('[data-testid="link-confirm"]').click();
    await flushPromises();

    expect(wrapper.emitted("insert")).toEqual([["[使用文档](https://docs.example.com/a%281%29)"]]);
    expect(wrapper.emitted("update:show")).toEqual([[false]]);

    await wrapper.setProps({ show: false });
    await flushPromises();
    await wrapper.setProps({ show: true, initialText: "" });
    await flushPromises();
    expect(queryBody<HTMLInputElement>('[data-testid="link-label-input"] input').value).toBe("");
    expect(queryBody<HTMLInputElement>('[data-testid="link-url-input"] input').value).toBe("");
  });
});
