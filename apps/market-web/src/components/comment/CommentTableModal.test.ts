// @vitest-environment jsdom
import { flushPromises, mount } from "@vue/test-utils";
import { afterEach, describe, expect, it } from "vite-plus/test";
import CommentTableModal from "./CommentTableModal.vue";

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

describe("CommentTableModal", () => {
  let wrapper: ReturnType<typeof mount> | null = null;

  afterEach(() => {
    wrapper?.unmount();
    wrapper = null;
  });

  it("renders a default 3x2 editable grid, edits cells, adjusts dimensions, and inserts GFM table", async () => {
    wrapper = mount(CommentTableModal, {
      props: { show: true },
      attachTo: document.body,
    });
    await flushPromises();

    expect(document.body.querySelectorAll('[data-testid^="table-header-input-"]')).toHaveLength(3);
    expect(document.body.querySelectorAll('[data-testid^="table-cell-input-"]')).toHaveLength(6);

    await setInputValue("table-header-input-0", "环境");
    await setInputValue("table-header-input-1", "状态");
    await setInputValue("table-cell-input-0-0", "Python 3.12");
    await setInputValue("table-cell-input-0-1", "正常 | 通过");

    queryBody<HTMLButtonElement>('[data-testid="table-align-1"]').click();
    await flushPromises();
    expect(queryBody('[data-testid="table-align-1"]').textContent?.trim()).toBe("居中");

    queryBody<HTMLButtonElement>('[data-testid="table-add-row"]').click();
    await flushPromises();
    expect(document.body.querySelectorAll('[data-testid^="table-cell-input-"]')).toHaveLength(9);
    expect(queryBody<HTMLInputElement>('[data-testid="table-cell-input-0-0"] input').value).toBe(
      "Python 3.12",
    );

    queryBody<HTMLButtonElement>('[data-testid="table-remove-col-2"]').click();
    await flushPromises();
    expect(document.body.querySelectorAll('[data-testid^="table-header-input-"]')).toHaveLength(2);
    expect(queryBody<HTMLInputElement>('[data-testid="table-header-input-0"] input').value).toBe(
      "环境",
    );

    queryBody<HTMLButtonElement>('[data-testid="table-confirm"]').click();
    await flushPromises();

    expect(wrapper.emitted("insert")).toEqual([
      [
        [
          "| 环境 | 状态 |",
          "| --- | :---: |",
          "| Python 3.12 | 正常 \\| 通过 |",
          "|  |  |",
          "|  |  |",
        ].join("\n"),
      ],
    ]);
    expect(wrapper.emitted("update:show")).toEqual([[false]]);
  });

  it("supports Ctrl+Enter submit and resets draft when reopened", async () => {
    wrapper = mount(CommentTableModal, {
      props: { show: true },
      attachTo: document.body,
    });
    await flushPromises();

    await setInputValue("table-header-input-0", "临时列");
    await setInputValue("table-cell-input-0-0", "临时值");

    const modalBody = queryBody<HTMLElement>(".comment-table-modal-body");
    modalBody.dispatchEvent(
      new KeyboardEvent("keydown", { key: "Enter", ctrlKey: true, bubbles: true }),
    );
    await flushPromises();

    expect(wrapper.emitted("insert")).toHaveLength(1);
    expect(wrapper.emitted("update:show")).toEqual([[false]]);

    await wrapper.setProps({ show: false });
    await flushPromises();
    await wrapper.setProps({ show: true });
    await flushPromises();

    expect(queryBody<HTMLInputElement>('[data-testid="table-header-input-0"] input').value).toBe(
      "",
    );
    expect(queryBody<HTMLInputElement>('[data-testid="table-cell-input-0-0"] input').value).toBe(
      "",
    );
  });
});
