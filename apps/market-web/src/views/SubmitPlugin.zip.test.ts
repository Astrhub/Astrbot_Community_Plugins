// @vitest-environment jsdom
import { flushPromises, mount } from "@vue/test-utils";
import { createPinia } from "pinia";
import { createMemoryHistory, createRouter } from "vue-router";
import { NRadioGroup, NSelect } from "naive-ui";
import { afterEach, describe, expect, it, onTestFinished, vi } from "vite-plus/test";
import AuthModal from "@/components/AuthModal.vue";
import SubmitPluginButton from "@/components/SubmitPluginButton.vue";
import ZipPackageUploadCard from "@/components/zip/ZipPackageUploadCard.vue";
import { chooseZip, clickUpload, zipFile } from "@/components/zip/zipUploadFixtures";
import { useAuthStore } from "@/stores/auth";
import { useSiteStore } from "@/stores/site";
import { precheckZipPackage } from "@/utils/zipPluginPrecheck";
import type { User } from "@/types";
import SubmitPlugin from "./SubmitPlugin.vue";

const messages = vi.hoisted(() => ({ success: vi.fn(), error: vi.fn(), warning: vi.fn() }));
vi.mock("naive-ui", async (original) => ({
  ...(await original<typeof import("naive-ui")>()),
  useMessage: () => messages,
}));
vi.mock("@/composables/useSeo", () => ({
  useSeo: vi.fn(),
  useSeoContext: () => ({ brandName: { value: "测试市场" } }),
}));

const publisher = {
  id: "alice",
  public_username: "Alice",
  email_verified: true,
  can_submit_plugin: false,
  can_submit_zip_plugin: true,
};
const plugin = { id: "p1", name: "astrbot_plugin_demo", hosting_mode: "zip", author: "Alice" };
const artifact = {
  id: "new",
  plugin_id: "p1",
  version: "1.0.1",
  normalized_version: "1.0.1",
  source_type: "upload",
  archive_sha256: "a".repeat(64),
  size_bytes: 125,
  review_status: "pending_review",
  publication_status: "unpublished",
  risk_level: "none",
  created_at: "",
  updated_at: "",
};

async function openZip(user: User | null = publisher) {
  const pinia = createPinia();
  const auth = useAuthStore(pinia);
  auth.currentUser = user;
  const site = useSiteStore(pinia);
  site.siteConfig.market.max_plugin_tags = 4;
  const refresh = vi.spyOn(auth, "loadCurrentUser").mockResolvedValue();
  const router = createRouter({
    history: createMemoryHistory(),
    routes: ["/submit", "/plugin-workbench", "/author/:username", "/settings/personal"].map(
      (path) => ({ path, component: SubmitPlugin }),
    ),
  });
  await router.push("/submit?mode=zip");
  const precheck = await precheckZipPackage(zipFile(), { hostingMode: "zip" });
  const receipt = () => Response.json({ plugin, artifact, precheck }, { status: 202 });
  const post = vi.fn(async (_body: FormData) => receipt());
  const forms: Array<[string, FormData]> = [];
  vi.stubGlobal("fetch", async (path: string, init: RequestInit) => {
    if (path.endsWith("/v1/me/plugin-grants")) return Response.json({ incoming: [], outgoing: [] });
    if (path.endsWith("/v1/me/plugins"))
      return Response.json({
        items: [plugin, { ...plugin, id: "git", hosting_mode: "git" }],
        delegated_items: [{ ...plugin, id: "p2" }],
      });
    const body = init.body as FormData;
    if (init.method === "POST") forms.push([path, body]);
    if (path.endsWith("/zip/precheck")) return Response.json(precheck);
    if (path.endsWith("/zip/submissions")) return post(body);
    if (path.endsWith("/p2/artifacts/upload"))
      return Response.json({ artifact: { ...artifact, plugin_id: "p2" } }, { status: 202 });
    throw new Error("意外请求：" + path);
  });
  const wrapper = mount(SubmitPlugin, {
    global: { plugins: [pinia, router], stubs: { teleport: true } },
  });
  onTestFinished(() => {
    wrapper.unmount();
    router.options.history.destroy();
  });
  await flushPromises();
  return { wrapper, auth, site, router, pinia, forms, refresh, post, receipt };
}

afterEach(() => {
  vi.unstubAllGlobals();
  vi.clearAllMocks();
});

describe("ZIP publishing", () => {
  it("keeps password login on the ZIP tab and renders crawlable entry links", async () => {
    const { wrapper, router, auth, pinia } = await openZip(null);
    const login = vi.spyOn(auth, "loginWithPassword").mockImplementation(async () => {
      auth.currentUser = publisher;
      return publisher;
    });
    await wrapper.get(".mode-alert button").trigger("click");
    await flushPromises();
    expect(wrapper.getComponent(AuthModal).props("destination")).toBe("/submit?mode=zip");
    await wrapper.get('input[placeholder="输入用户名或邮箱"]').setValue("alice@example.org");
    const password = wrapper.get('input[type="password"]');
    await password.setValue("test-password");
    await password.trigger("keyup.enter");
    await flushPromises();
    expect(login).toHaveBeenCalledOnce();
    expect(router.currentRoute.value.fullPath).toBe("/submit?mode=zip");
    expect(wrapper.findComponent(ZipPackageUploadCard).exists()).toBe(true);
    expect(wrapper.text()).toContain("v4.27.0");
    expect(wrapper.text()).not.toContain("绑定至少一个 OAuth");
    expect(wrapper.find(".form-actions, .import-metadata-btn").exists()).toBe(false);
    const button = mount(SubmitPluginButton, { global: { plugins: [pinia, router] } });
    expect(button.get('a[aria-label="提交插件"]').attributes("href")).toBe("/submit?mode=zip");
    button.unmount();
  });

  it("shows the /admin login link on ZIP mode in local storage mode when public login is disabled", async () => {
    const { wrapper, site } = await openZip(null);
    site.siteConfig.storage_mode = "local";
    site.siteConfig.auth = {
      ...site.siteConfig.auth,
      public_login_enabled: false,
      email_registration_enabled: false,
      github_login_enabled: false,
      oauth_providers: [],
    };
    await flushPromises();
    const adminLinks = wrapper.findAll('a[href="/admin"]');
    expect(adminLinks.length).toBeGreaterThanOrEqual(2);
    expect(wrapper.findComponent(AuthModal).exists()).toBe(false);
  });

  it("blocks closed submissions and explains active mutes", async () => {
    const { wrapper, auth, site } = await openZip();
    site.siteConfig.market.submissions_enabled = false;
    await flushPromises();
    expect(wrapper.text()).toContain("暂停插件提交");
    expect(wrapper.find('input[type="file"]').exists()).toBe(false);
    site.siteConfig.market.submissions_enabled = true;
    auth.currentUser = {
      ...publisher,
      muted_until: "2099-01-01T10:00:00Z",
      muted_reason: "违规发布",
    };
    await flushPromises();
    expect(wrapper.text()).toContain("违规发布");
    expect(wrapper.text()).toContain("2099");
    expect(wrapper.find('input[type="file"]').exists()).toBe(false);
  });

  it("uses the selected ZIP collaborator ID for both precheck and upload", async () => {
    const { wrapper, forms, post } = await openZip({
      ...publisher,
      is_developer: true,
      has_delegated_plugins: true,
    });
    wrapper.getComponent(NRadioGroup).vm.$emit("update:value", "update");
    await flushPromises();
    const select = wrapper.getComponent(NSelect);
    expect(select.props("options")?.map((item) => item.value)).toEqual(["p1", "p2"]);
    select.vm.$emit("update:value", "p2");
    await flushPromises();
    expect(wrapper.getComponent(ZipPackageUploadCard).props()).toMatchObject({
      mode: "upload-artifact",
      pluginId: "p2",
      hostingMode: "zip",
      expectedName: plugin.name,
      expectedAuthor: "Alice",
      maxPluginTags: 4,
    });
    const file = await chooseZip(wrapper);
    await clickUpload(wrapper);
    expect(forms.map(([path]) => path)).toEqual([
      "/v1/plugins/zip/precheck",
      "/v1/plugins/p2/artifacts/upload",
    ]);
    expect(forms[0]![1].get("plugin_id")).toBe("p2");
    expect(forms[1]![1].get("file")).toBe(file);
    expect(post).not.toHaveBeenCalled();
    expect(wrapper.get('.zip-submission-result a[href*="artifact"]').attributes("href")).toBe(
      "/plugin-workbench?artifact=new",
    );
  });

  it("preserves retries, changes keys with category, and refreshes the publisher after creation", async () => {
    const { wrapper, post, refresh } = await openZip();
    post.mockRejectedValueOnce(new TypeError("断开")).mockRejectedValueOnce(new TypeError("断开"));
    await chooseZip(wrapper);
    await clickUpload(wrapper);
    await clickUpload(wrapper);
    const select = wrapper.getComponent(NSelect);
    select.vm.$emit("update:value", "utility");
    await flushPromises();
    await clickUpload(wrapper);
    const keys = post.mock.calls.map(([body]) => body.get("idempotency_key"));
    expect(keys).toHaveLength(3);
    expect(keys[0]).toBeTruthy();
    expect(keys[1]).toBe(keys[0]);
    expect(keys[2]).not.toBe(keys[1]);
    expect(post.mock.calls[2]![0].get("category")).toBe("utility");
    expect(refresh).toHaveBeenCalledWith({ force: true });
    expect(wrapper.get('a[href="/author/Alice"]').text()).toContain("我的插件");
    expect(wrapper.get('a[href="/plugin-workbench?artifact=new"]').text()).toContain("工作台");
    select.vm.$emit("update:value", null);
    await flushPromises();
    expect(wrapper.find(".zip-submission-result").exists()).toBe(false);
    await clickUpload(wrapper);
    expect(wrapper.find(".zip-submission-result").exists()).toBe(true);
    await chooseZip(wrapper, zipFile("", "next.zip"));
    expect(wrapper.find(".zip-submission-result").exists()).toBe(false);
  });

  it.each([true, false])(
    "locks POST and ignores the prior account's response (success: %s)",
    async (success) => {
      const { wrapper, auth, post, refresh, receipt } = await openZip();
      const first = Promise.withResolvers<Response>();
      const second = Promise.withResolvers<Response>();
      post.mockReturnValueOnce(first.promise).mockReturnValueOnce(second.promise);
      await chooseZip(wrapper);
      await clickUpload(wrapper);
      expect(wrapper.get<HTMLInputElement>('input[type="file"]').element.disabled).toBe(true);
      expect(wrapper.getComponent(NSelect).props("disabled")).toBe(true);
      await clickUpload(wrapper);
      expect(post).toHaveBeenCalledOnce();
      auth.currentUser = { ...publisher, id: "bob", public_username: "Bob" };
      await flushPromises();
      expect(wrapper.text()).not.toContain("demo.zip");
      await chooseZip(wrapper, zipFile("", "bob.zip"));
      await clickUpload(wrapper);
      if (success) first.resolve(receipt());
      else first.reject(new Error("过期错误"));
      await flushPromises();
      expect(wrapper.getComponent(ZipPackageUploadCard).props("submitting")).toBe(true);
      expect(wrapper.find(".zip-submission-result").exists()).toBe(false);
      expect(messages.error).not.toHaveBeenCalled();
      expect(refresh).not.toHaveBeenCalledWith({ force: true });
      second.resolve(receipt());
      await flushPromises();
      expect(wrapper.get('a[href="/author/Bob"]').text()).toContain("我的插件");
    },
  );
});
