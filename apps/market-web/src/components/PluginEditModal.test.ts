// @vitest-environment jsdom
import { mount } from "@vue/test-utils";
import { describe, expect, it, vi } from "vite-plus/test";
import PluginEditModal from "./PluginEditModal.vue";
import type { Plugin } from "@/types";

vi.mock("naive-ui", async (importOriginal) => {
  const original = await importOriginal<typeof import("naive-ui")>();
  const { defineComponent, h } = await import("vue");
  return {
    ...original,
    NModal: defineComponent({
      name: "NModal",
      props: { show: Boolean },
      setup:
        (props, { slots }) =>
        () =>
          props.show
            ? h("section", { class: "modal-stub", role: "dialog" }, [
                slots.header?.(),
                slots.default?.(),
                slots.footer?.(),
              ])
            : null,
    }),
  };
});

vi.mock("@/composables/useExternalOpenConfirm", () => ({
  useExternalOpenConfirm: () => ({ confirmExternalOpen: vi.fn() }),
}));

const plugin: Plugin = {
  id: "demo",
  name: "astrbot_plugin_demo",
  display_name: "Demo",
  desc: "Initial desc",
  version: "1.0.0",
  logo: "",
  tags: ["demo"],
  category: "utility",
  social_link: "https://example.com/alice",
  stars: 0,
  likes: 0,
  comments_count: 0,
  list_index: 0,
  status: "listed",
  cdn_enabled: true,
};

function mountModal(propsOverride: Record<string, unknown> = {}) {
  return mount(PluginEditModal, {
    props: {
      show: true,
      plugin,
      ...propsOverride,
    },
    global: {
      stubs: {
        RouterLink: {
          props: ["to"],
          template: '<a class="modal-detail-link" :data-to="to"><slot /></a>',
        },
      },
    },
  });
}

describe("PluginEditModal", () => {
  it("shows 未知 when the plugin version is missing", () => {
    const wrapper = mountModal({ plugin: { ...plugin, version: "" } });
    expect(wrapper.get(".modal-sub").text()).toContain("未知");
    wrapper.unmount();
  });

  it("emits CDN toggle and waits for confirmed server state without clobbering unsaved draft", async () => {
    const wrapper = mountModal();
    const displayInput = wrapper.get("input#edit-display-name-demo");
    await displayInput.setValue("Draft Name");

    const control = wrapper.get('[role="switch"]');
    expect(control.attributes("aria-checked")).toBe("true");
    await control.trigger("click");
    expect(wrapper.emitted("toggleCdn")).toEqual([[{ plugin, enabled: false }]]);
    expect(control.attributes("aria-checked")).toBe("true");

    await wrapper.setProps({ plugin: { ...plugin, cdn_enabled: false } });
    expect(control.attributes("aria-checked")).toBe("false");
    expect((displayInput.element as HTMLInputElement).value).toBe("Draft Name");
    expect(wrapper.text()).toContain("CDN 已关闭，仍可通过原 Git 仓库安装");
    wrapper.unmount();
  });

  it("prevents overlapping toggles while a plugin action is pending", async () => {
    const wrapper = mountModal({ busyAction: "cdn" });
    await wrapper.get('[role="switch"]').trigger("click");
    expect(wrapper.emitted("toggleCdn")).toBeUndefined();
    wrapper.unmount();
  });

  it.each([undefined, false, true])(
    "keeps whitelist %s until confirmed by the server",
    async (value) => {
      const targetPlugin = { ...plugin, ...(value === undefined ? {} : { cdn_whitelist: value }) };
      const wrapper = mountModal({ plugin: targetPlugin, isAdminUser: true });
      const control = wrapper.get('[aria-labelledby="modal-cdn-wl-label-demo"]');
      const state = wrapper.get("#modal-cdn-wl-state-demo");
      const enabled = value === true;
      expect(control.attributes("aria-checked")).toBe(String(enabled));
      expect(state.text()).toBe(enabled ? "已开启" : "已关闭");
      await control.trigger("click");
      await wrapper.setProps({ busyAction: "whitelist" });
      await control.trigger("click");
      expect(control.attributes("tabindex")).toBe("0");
      expect(control.attributes("aria-checked")).toBe(String(enabled));
      expect(state.text()).toBe("保存中…");
      expect(wrapper.emitted("toggleCdn")).toEqual([
        [{ plugin: targetPlugin, enabled: true, whitelist: !enabled }],
      ]);
      await wrapper.setProps({
        busyAction: "",
        plugin: { ...targetPlugin, cdn_whitelist: !enabled },
      });
      expect(control.attributes("aria-checked")).toBe(String(!enabled));
      expect(state.text()).toBe(enabled ? "已关闭" : "已开启");
      wrapper.unmount();
    },
  );

  it("submits trimmed draft changes via save event", async () => {
    const wrapper = mountModal();
    await wrapper.get("input#edit-display-name-demo").setValue("  Updated Demo  ");
    await wrapper.get("textarea#edit-description-demo").setValue("  Better desc  ");
    await wrapper.get("input#edit-social-link-demo").setValue("  https://alice.dev  ");

    const saveButton = wrapper.findAll("button").find((btn) => btn.text().includes("保存修改"));
    expect(saveButton).toBeTruthy();
    await saveButton!.trigger("click");

    expect(wrapper.emitted("save")).toEqual([
      [
        {
          plugin,
          changes: {
            display_name: "Updated Demo",
            desc: "Better desc",
            tags: ["demo"],
            category: "utility",
            social_link: "https://alice.dev",
          },
        },
      ],
    ]);
    wrapper.unmount();
  });

  it("hides whitelist switch and shows collaborator notice without exposing repo in save payload", async () => {
    const collaboratorPlugin: Plugin = {
      ...plugin,
      management_role: "collaborator",
      delegated_owner_username: "alice",
      cdn_whitelist: true,
    };
    const wrapper = mountModal({ plugin: collaboratorPlugin, isAdminUser: true });

    expect(wrapper.find('[aria-labelledby="modal-cdn-wl-label-demo"]').exists()).toBe(false);
    expect(wrapper.find('[aria-labelledby="modal-cdn-label-demo"]').exists()).toBe(true);
    expect(wrapper.get(".collaborator-note").text()).toContain(
      "当前以协作者身份管理（由 @alice 授权）；仓库地址修改与协作者管理仅限主号操作",
    );

    await wrapper.get("input#edit-display-name-demo").setValue("协作者修改");
    const saveButton = wrapper.findAll("button").find((btn) => btn.text().includes("保存修改"))!;
    await saveButton.trigger("click");

    const saved = wrapper.emitted("save")?.[0]?.[0] as {
      changes: Record<string, unknown>;
    };
    expect(saved.changes).toEqual({
      display_name: "协作者修改",
      desc: "Initial desc",
      tags: ["demo"],
      category: "utility",
      social_link: "https://example.com/alice",
    });
    expect(saved.changes).not.toHaveProperty("repo");
    wrapper.unmount();
  });

  it("renders detail link only when plugin is listed and has a canonical owner path", () => {
    const withoutOwner = mountModal();
    expect(withoutOwner.find(".modal-detail-link").exists()).toBe(false);
    withoutOwner.unmount();

    const unlisted = mountModal({
      plugin: { ...plugin, status: "unlisted", owner_username: "Alice" },
    });
    expect(unlisted.find(".modal-detail-link").exists()).toBe(false);
    unlisted.unmount();

    const listed = mountModal({
      plugin: { ...plugin, status: "listed", owner_username: "Alice" },
    });
    expect(listed.get(".modal-detail-link").attributes("data-to")).toBe(
      "/plugin/Alice/astrbot_plugin_demo",
    );
    listed.unmount();
  });
  it("locks ZIP hosting identity and keeps CDN enabled", () => {
    const wrapper = mountModal({
      plugin: {
        ...plugin,
        hosting_mode: "zip",
        cdn_enabled: false,
        repo: "",
        author: "Zip Author",
      },
      isAdminUser: true,
    });

    expect(wrapper.get(".zip-hosting-note").text()).toContain("不可修改插件名和作者标识");
    expect(
      wrapper
        .get('.zip-identity-lock .n-input[aria-label="插件名（已锁定）"] input')
        .attributes("disabled"),
    ).toBeDefined();
    expect(
      wrapper
        .get('.zip-identity-lock .n-input[aria-label="作者标识（已锁定）"] input')
        .attributes("disabled"),
    ).toBeDefined();
    expect(
      wrapper
        .get('.zip-identity-lock .n-input[aria-label="Git 仓库（已锁定）"] input')
        .attributes("disabled"),
    ).toBeDefined();
    expect(wrapper.get('[role="switch"]').attributes("aria-checked")).toBe("true");
    expect(wrapper.get('[role="switch"]').attributes("aria-disabled")).toBe("true");
    expect(wrapper.find('[aria-labelledby="modal-cdn-wl-label-demo"]').exists()).toBe(false);
    wrapper.unmount();
  });
});
