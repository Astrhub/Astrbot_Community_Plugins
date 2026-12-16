// @vitest-environment jsdom
import { defineComponent, h } from "vue";
import { flushPromises, mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";
import { NCheckbox, NMessageProvider } from "naive-ui";
import { describe, expect, it, vi } from "vite-plus/test";
import AuthModal from "./AuthModal.vue";
import { usePluginStore } from "@/stores/plugins";
import { useSiteStore } from "@/stores/site";

vi.mock("naive-ui", async (importOriginal) => {
  const original = await importOriginal<typeof import("naive-ui")>();
  const { defineComponent: defComp, h: createEl } = await import("vue");
  return {
    ...original,
    NModal: defComp({
      name: "NModalStub",
      props: { show: { type: Boolean, default: false } },
      setup(props, { slots }) {
        return () =>
          props.show ? createEl("div", { class: "modal-stub" }, slots.default?.()) : null;
      },
    }),
  };
});

function mountAuthModal(configure?: (store: ReturnType<typeof useSiteStore>) => void) {
  const pinia = createPinia();
  setActivePinia(pinia);
  const store = usePluginStore();
  const siteStore = useSiteStore();
  siteStore.siteConfig.auth.public_login_enabled = true;
  siteStore.siteConfig.auth.github_login_enabled = true;
  siteStore.siteConfig.auth.github_app_enabled = true;
  siteStore.siteConfig.auth.github_app_configured = true;
  siteStore.siteConfig.auth.oauth_providers = [
    {
      provider: "github",
      label: "GitHub",
      host: "github.com",
      instance_url: "https://github.com",
      enabled: true,
      configured: true,
      login_path: "/v1/auth/github/login",
    },
  ];
  configure?.(siteStore);
  const loginWithPasswordSpy = vi
    .spyOn(store, "loginWithPassword")
    .mockResolvedValue({ id: "u1", role: "user" });
  const loginWithGithubSpy = vi.spyOn(store, "loginWithGithub").mockImplementation(() => {});

  const Host = defineComponent({
    setup() {
      return () => h(NMessageProvider, null, { default: () => h(AuthModal, { show: true }) });
    },
  });

  const wrapper = mount(Host, {
    global: { plugins: [pinia] },
  });

  return { wrapper, store, loginWithPasswordSpy, loginWithGithubSpy };
}

describe("AuthModal trust device option", () => {
  it("defaults to untrusted (7 days) and passes trust_device=true when checked", async () => {
    const { wrapper, loginWithPasswordSpy, loginWithGithubSpy } = mountAuthModal();

    const inputs = wrapper.findAll("input");
    const usernameInput = inputs.find((el) => el.attributes("placeholder")?.includes("用户名"));
    const passwordInput = inputs.find((el) => el.attributes("type") === "password");
    expect(usernameInput).toBeDefined();
    expect(passwordInput).toBeDefined();

    await usernameInput!.setValue("alice");
    await passwordInput!.setValue("password123");

    const loginBtn = wrapper.findAll("button").find((btn) => btn.text().trim() === "登录");
    expect(loginBtn).toBeDefined();
    await loginBtn!.trigger("click");
    await flushPromises();
    expect(loginWithPasswordSpy).toHaveBeenLastCalledWith({
      username: "alice",
      password: "password123",
      trust_device: false,
    });

    const trustCheckbox = wrapper
      .findAllComponents(NCheckbox)
      .find((box) => box.text().includes("信任此设备"));
    expect(trustCheckbox).toBeDefined();
    trustCheckbox!.vm.$emit("update:checked", true);
    await flushPromises();

    await loginBtn!.trigger("click");
    await flushPromises();
    expect(loginWithPasswordSpy).toHaveBeenLastCalledWith({
      username: "alice",
      password: "password123",
      trust_device: true,
    });

    const githubBtn = wrapper.findAll("button").find((btn) => btn.text().includes("GitHub 登录"));
    expect(githubBtn).toBeDefined();
    await githubBtn!.trigger("click");
    expect(loginWithGithubSpy).toHaveBeenLastCalledWith(undefined, { trustDevice: true });

    wrapper.unmount();
  });

  it("shows the GitHub App hint only when the App is enabled and configured with a login method", () => {
    const githubEnabled = mountAuthModal();
    expect(githubEnabled.wrapper.text()).toContain("通过 GitHub App 授权组织仓库");
    githubEnabled.wrapper.unmount();

    const emailOnly = mountAuthModal((store) => {
      store.siteConfig.auth.github_login_enabled = false;
      store.siteConfig.auth.oauth_providers = [];
      store.siteConfig.auth.email_registration_enabled = true;
    });
    expect(emailOnly.wrapper.text()).toContain("通过 GitHub App 授权组织仓库");
    emailOnly.wrapper.unmount();

    const notConfigured = mountAuthModal((store) => {
      store.siteConfig.auth.github_app_configured = false;
    });
    expect(notConfigured.wrapper.text()).not.toContain("通过 GitHub App 授权组织仓库");
    notConfigured.wrapper.unmount();

    const appDisabled = mountAuthModal((store) => {
      store.siteConfig.auth.github_app_enabled = false;
    });
    expect(appDisabled.wrapper.text()).not.toContain("通过 GitHub App 授权组织仓库");
    appDisabled.wrapper.unmount();

    const allDisabled = mountAuthModal((store) => {
      store.siteConfig.auth.github_login_enabled = false;
      store.siteConfig.auth.oauth_providers = [];
      store.siteConfig.auth.email_registration_enabled = false;
    });
    expect(allDisabled.wrapper.text()).not.toContain("通过 GitHub App 授权组织仓库");
    allDisabled.wrapper.unmount();
  });
});
