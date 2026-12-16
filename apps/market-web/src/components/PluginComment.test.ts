// @vitest-environment jsdom
import { flushPromises, mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";
import { beforeEach, describe, expect, it, vi } from "vite-plus/test";
import type { Comment } from "@/types";

const messageWarning = vi.fn();
const dialogInfo = vi.fn();

vi.mock("naive-ui", async (importOriginal) => {
  const original = await importOriginal<typeof import("naive-ui")>();
  return {
    ...original,
    useDialog: () => ({
      info: dialogInfo,
    }),
    useMessage: () => ({
      warning: messageWarning,
      error: vi.fn(),
      success: vi.fn(),
    }),
  };
});

vi.mock("md-editor-v3", async () => {
  const { defineComponent, h } = await import("vue");
  return {
    config: vi.fn(),
    MdEditor: defineComponent({
      name: "MdEditor",
      props: {
        id: { type: String, default: "" },
        modelValue: { type: String, default: "" },
        placeholder: { type: String, default: "" },
        disabled: { type: Boolean, default: false },
        theme: { type: String, default: "light" },
        toolbars: { type: Array, default: () => [] },
      },
      emits: ["update:modelValue"],
      setup(props, { emit, slots, expose }) {
        expose({
          insert(generate: (selectedText: string) => { targetValue: string }) {
            const { targetValue } = generate("");
            emit(
              "update:modelValue",
              props.modelValue ? `${props.modelValue}${targetValue}` : targetValue,
            );
          },
          focus: vi.fn(),
        });
        return () => {
          const customToolbars = slots.defToolbars?.() ?? [];
          const visibleToolbars = (props.toolbars as unknown[])
            .filter((item): item is number => typeof item === "number")
            .map((index) => customToolbars[index])
            .filter(Boolean);
          return h("div", { class: "mock-md-editor-shell" }, [
            visibleToolbars.length > 0
              ? h("div", { class: "mock-md-toolbars" }, visibleToolbars)
              : null,
            h("textarea", {
              "data-testid": props.id,
              "data-theme": props.theme,
              value: props.modelValue,
              placeholder: props.placeholder,
              disabled: props.disabled,
              onInput: (event: Event) =>
                emit("update:modelValue", (event.target as HTMLTextAreaElement).value),
            }),
          ]);
        };
      },
    }),
    NormalToolbar: defineComponent({
      name: "NormalToolbar",
      props: {
        title: { type: String, default: "" },
        disabled: { type: Boolean, default: false },
      },
      emits: ["onClick"],
      setup(props, { emit, slots }) {
        return () =>
          h(
            "button",
            {
              type: "button",
              title: props.title,
              "aria-label": props.title,
              disabled: props.disabled,
              onClick: (event: MouseEvent) => emit("onClick", event),
            },
            slots.default?.(),
          );
      },
    }),
    MdPreview: defineComponent({
      name: "MdPreview",
      props: {
        id: { type: String, default: "" },
        modelValue: { type: String, default: "" },
        theme: { type: String, default: "light" },
        sanitize: { type: Function, default: undefined },
      },
      setup(props) {
        return () =>
          h(
            "div",
            {
              class: "mock-md-preview",
              "data-testid": props.id,
              "data-theme": props.theme,
            },
            props.modelValue,
          );
      },
    }),
  };
});

import PluginComment from "./PluginComment.vue";
import { usePluginStore } from "@/stores/plugins";
import { useAuthStore } from "@/stores/auth";

const RouterLinkStub = {
  props: ["to"],
  template: "<a :href=\"typeof to === 'string' ? to : ''\"><slot /></a>",
};

function makeComments(): Comment[] {
  return [
    {
      id: "c1",
      plugin_id: "p1",
      user_id: "u1",
      public_username: "alice",
      github_login: "alice",
      avatar_url: "/v1/storage/public/stobj_alice?v=123456",
      body: "**很好用**",
      likes: 3,
      liked: true,
      floor: 1,
      is_admin: true,
      is_plugin_author: true,
      can_delete: true,
      created_at: new Date().toISOString(),
    },
    {
      id: "c2",
      plugin_id: "p1",
      user_id: "u2",
      parent_id: "c1",
      public_username: "gl_bob",
      github_login: "gl_bob",
      avatar_url: "https://gitlab.com/uploads/avatar.png",
      body: "回复 `支持`",
      likes: 1,
      liked: false,
      floor: 2,
      is_admin: false,
      is_plugin_author: false,
      can_delete: false,
      created_at: new Date().toISOString(),
    },
  ];
}

function mountComments(props: Record<string, unknown> = {}, withUser = true, apiBaseUrl = "") {
  const pinia = createPinia();
  setActivePinia(pinia);
  const store = usePluginStore(pinia);
  const authStore = useAuthStore(pinia);
  if (apiBaseUrl) {
    Object.defineProperty(store, "apiBaseUrl", {
      value: apiBaseUrl,
      configurable: true,
    });
  }
  if (withUser) {
    authStore.currentUser = {
      id: "u1",
      public_username: "alice",
      effective_avatar_url: "/v1/storage/public/stobj_alice?v=123456",
      avatar_backend: "uploaded",
    };
  }
  return mount(PluginComment, {
    props: {
      comments: makeComments(),
      commentsEnabled: true,
      likesEnabled: true,
      ...props,
    },
    global: {
      plugins: [pinia],
      stubs: {
        RouterLink: RouterLinkStub,
      },
    },
  });
}

describe("PluginComment", () => {
  beforeEach(() => {
    messageWarning.mockClear();
    dialogInfo.mockClear();
  });

  it("renders user avatars, overseas avatar proxy URLs, fallback initials, and author links", async () => {
    const wrapper = mountComments();
    await flushPromises();
    await vi.dynamicImportSettled();
    await flushPromises();

    const commentCard = wrapper.get(".comment-card");
    const rootAvatar = commentCard.get("img.comment-avatar__img");
    expect(rootAvatar.attributes("src")).toBe("/v1/storage/public/stobj_alice?v=123456");

    const replyAvatar = wrapper.get(".reply-thread img.comment-avatar__img");
    expect(replyAvatar.attributes("src")).toBe("/v1/authors/gl_bob/avatar");

    const authorLinks = wrapper
      .findAll("a.comment-author-link")
      .map((node) => node.attributes("href"));
    expect(authorLinks).toEqual(["/author/alice", "/author/gl_bob"]);

    await replyAvatar.trigger("error");
    expect(wrapper.get(".reply-thread .comment-avatar__initial").text()).toBe("G");
    wrapper.unmount();

    const crossOriginWrapper = mountComments({}, true, "https://api.example.com");
    await flushPromises();
    expect(crossOriginWrapper.get(".comment-card img.comment-avatar__img").attributes("src")).toBe(
      "https://api.example.com/v1/storage/public/stobj_alice?v=123456",
    );
    expect(crossOriginWrapper.get(".reply-thread img.comment-avatar__img").attributes("src")).toBe(
      "https://api.example.com/v1/authors/gl_bob/avatar",
    );
    crossOriginWrapper.unmount();
  });

  it("renders icon action pills for like, reply, and delete and emits payloads", async () => {
    const wrapper = mountComments();
    await flushPromises();
    await vi.dynamicImportSettled();
    await flushPromises();

    const likeButtons = wrapper.findAll("button.action-pill--like");
    expect(likeButtons).toHaveLength(2);
    expect(likeButtons[0].classes()).toContain("is-liked");
    expect(likeButtons[0].attributes("aria-pressed")).toBe("true");
    expect(likeButtons[0].text()).toContain("已赞");
    expect(likeButtons[0].text()).toContain("3");
    expect(likeButtons[0].find(".n-icon svg").exists()).toBe(true);

    const replyButton = wrapper.findAll(".comment-card .action-pill")[1];
    expect(replyButton.find(".n-icon svg").exists()).toBe(true);

    const deleteButton = wrapper.get(".comment-card button.action-pill--danger");
    expect(deleteButton.find(".n-icon svg").exists()).toBe(true);

    await likeButtons[0].trigger("click");
    expect(wrapper.emitted("like")?.[0]?.[0]).toMatchObject({
      liked: false,
      comment: { id: "c1" },
    });

    await deleteButton.trigger("click");
    expect(wrapper.emitted("delete")?.[0]?.[0]).toMatchObject({ id: "c1" });
    wrapper.unmount();
  });

  it("submits markdown root comments and nested replies", async () => {
    const wrapper = mountComments({ comments: [] });
    await flushPromises();
    await vi.dynamicImportSettled();
    await flushPromises();

    const composer = wrapper.get('[data-testid="plugin-comment-composer"]');
    await composer.setValue("## 标题\n\n`hello`");
    await wrapper.get(".comment-composer__footer button").trigger("click");

    const submitEvents = wrapper.emitted("submit");
    expect(submitEvents).toHaveLength(1);
    const rootPayload = submitEvents![0][0] as {
      body: string;
      parent_id: string | null;
      done?: () => void;
    };
    expect(rootPayload.body).toBe("## 标题\n\n`hello`");
    expect(rootPayload.parent_id).toBeNull();
    rootPayload.done?.();
    await flushPromises();
    expect((composer.element as HTMLTextAreaElement).value).toBe("");
    wrapper.unmount();
  });

  it("toggles reply editor and respects commentsEnabled=false and likesEnabled=false", async () => {
    const wrapper = mountComments();
    await flushPromises();
    await vi.dynamicImportSettled();
    await flushPromises();

    const replyToggle = wrapper.findAll(".comment-card .action-pill")[1];
    await replyToggle.trigger("click");
    await flushPromises();
    await vi.dynamicImportSettled();
    await flushPromises();

    const replyInput = wrapper.get('[data-testid="plugin-comment-reply-c1"]');
    await replyInput.setValue("收到，感谢反馈");
    await wrapper.get(".reply-composer__actions button.n-button--primary-type").trigger("click");

    const replyPayload = wrapper.emitted("submit")?.[0]?.[0] as {
      body: string;
      parent_id: string | null;
      done?: () => void;
    };
    expect(replyPayload.body).toBe("收到，感谢反馈");
    expect(replyPayload.parent_id).toBe("c1");
    replyPayload.done?.();
    await flushPromises();
    expect(wrapper.find(".reply-composer").exists()).toBe(false);
    wrapper.unmount();

    const disabledWrapper = mountComments({ commentsEnabled: false, likesEnabled: false }, false);
    await flushPromises();
    expect(disabledWrapper.text()).toContain("当前站点已关闭评论。");
    expect(disabledWrapper.find("button.action-pill--like").exists()).toBe(false);
    const disabledReplyButton = disabledWrapper.find(".comment-card button.action-pill");
    expect(disabledReplyButton.attributes("disabled")).toBeDefined();
    await disabledReplyButton.trigger("click");
    await flushPromises();
    expect(disabledWrapper.find(".reply-composer").exists()).toBe(false);
    disabledWrapper.unmount();
  });

  it("opens the link, image, and table modals from custom toolbars and inserts formatted markdown", async () => {
    const wrapper = mountComments({ comments: [] });
    await flushPromises();
    await vi.dynamicImportSettled();
    await flushPromises();

    await wrapper.get('button[title="插入链接"]').trigger("click");
    const labelInput = await vi.waitFor(() => {
      const el = document.body.querySelector<HTMLInputElement>(
        '[data-testid="link-label-input"] input',
      );
      expect(el).not.toBeNull();
      return el!;
    });
    const urlInput = document.body.querySelector<HTMLInputElement>(
      '[data-testid="link-url-input"] input',
    );
    expect(urlInput).not.toBeNull();
    labelInput.value = "配置文档";
    labelInput.dispatchEvent(new Event("input", { bubbles: true }));
    urlInput!.value = "https://docs.example.com";
    urlInput!.dispatchEvent(new Event("input", { bubbles: true }));
    await flushPromises();
    document.body.querySelector<HTMLButtonElement>('[data-testid="link-confirm"]')?.click();
    await flushPromises();

    await wrapper.get('button[title="插入表格"]').trigger("click");
    const headerInput = await vi.waitFor(() => {
      const el = document.body.querySelector<HTMLInputElement>(
        '[data-testid="table-header-input-0"] input',
      );
      expect(el).not.toBeNull();
      return el!;
    });
    const cellInput = document.body.querySelector<HTMLInputElement>(
      '[data-testid="table-cell-input-0-0"] input',
    );
    expect(cellInput).not.toBeNull();

    headerInput.value = "版本";
    headerInput.dispatchEvent(new Event("input", { bubbles: true }));
    cellInput!.value = "v1.0.0";
    cellInput!.dispatchEvent(new Event("input", { bubbles: true }));
    await flushPromises();

    document.body.querySelector<HTMLButtonElement>('[data-testid="table-confirm"]')?.click();
    await flushPromises();

    const composer = wrapper.get<HTMLTextAreaElement>('[data-testid="plugin-comment-composer"]');
    expect(composer.element.value).toContain("[配置文档](https://docs.example.com/)");
    expect(composer.element.value).toContain("| 版本 | 列 2 | 列 3 |");
    expect(composer.element.value).toContain("| v1.0.0 |  |  |");
    wrapper.unmount();
  });
});
