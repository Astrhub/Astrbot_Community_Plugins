// @vitest-environment jsdom
import { DOMWrapper, flushPromises, mount } from "@vue/test-utils";
import { afterEach, describe, expect, it, onTestFinished, vi } from "vite-plus/test";
import PluginInstallDialog from "./PluginInstallDialog.vue";

const plugin = { author: "饰乐 +&", name: "MiX" };
const registryUrl = "https://team.example/registry/plugins.json?channel=A%2BB";
const storageKey = "astrhub_webui_base_url_v1";

async function openInstallDialog() {
  const host = document.body.appendChild(document.createElement("div"));
  const wrapper = mount(PluginInstallDialog, {
    props: { plugin, registryUrl },
    attachTo: host,
    global: { stubs: { transition: false } },
  });
  onTestFinished(() => {
    wrapper.unmount();
    host.remove();
  });
  const trigger = wrapper.get('button[aria-haspopup="dialog"]');
  async function open() {
    await trigger.trigger("click");
    await flushPromises();
    return new DOMWrapper(document.body).get<HTMLElement>(
      '[role="dialog"][aria-label="安装到 AstrBot"]',
    );
  }
  return { open, dialog: await open() };
}

async function typeAddress(dialog: Pick<DOMWrapper<HTMLElement>, "get">, value: string) {
  const address = dialog.get<HTMLInputElement>("#install-webui-address");
  address.element.value = value;
  await address.trigger("input");
}

async function clickNativeLink(anchor: Pick<DOMWrapper<HTMLAnchorElement>, "trigger">) {
  let intercepted: boolean | undefined;
  document.addEventListener(
    "click",
    (event) => {
      intercepted = event.defaultPrevented;
      event.preventDefault();
    },
    { once: true },
  );
  await anchor.trigger("click");
  expect(intercepted).toBe(false);
}

describe("PluginInstallDialog", () => {
  afterEach(() => {
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
    localStorage.clear();
  });

  it("offers only native install links and remembers the first WebUI address on activation", async () => {
    const writeText = vi.fn();
    vi.stubGlobal("navigator", { clipboard: { writeText } });
    const popup = vi.spyOn(window, "open").mockReturnValue(null);
    const fetch = vi.fn();
    vi.stubGlobal("fetch", fetch);
    const { dialog } = await openInstallDialog();
    const route = `extension/plugins?${new URLSearchParams({
      market_plugin_id: "饰乐 +&/MiX",
      registry_url: registryUrl,
    })}`;
    expect(dialog.findAll("a[href]").map((link) => link.attributes("href"))).toEqual([
      `astrbot://${route}`,
      `astrbot-launcher://${route}`,
    ]);
    expect(dialog.get('section[aria-label="Launcher"]').text()).toContain(
      "Core/WebUI 需要 v4.30.0",
    );

    const base = "http://localhost:6185/team/bot";
    await typeAddress(dialog, `${base}/?token=private#/settings`);
    expect(localStorage.getItem(storageKey)).toBeNull();
    expect(dialog.findAll("input, textarea")).toHaveLength(1);
    expect(dialog.findAll("button")).toHaveLength(1);
    expect(dialog.text()).not.toMatch(/复制|剪贴板|记住|忘记|手动安装|下载/);
    expect(dialog.findAll("a[href]")).toHaveLength(3);
    for (const [name, href] of [
      ["WebUI", `${base}/#/${route}`],
      ["Desktop", `astrbot://${route}`],
      ["Launcher", `astrbot-launcher://${route}`],
    ]) {
      const anchor = dialog.get<HTMLAnchorElement>(`section[aria-label="${name}"] a[href]`);
      expect(anchor.attributes("href")).toBe(href);
      expect(anchor.text()).toContain(`打开 ${name}`);
      expect(anchor.attributes("target")).toBeUndefined();
      expect(anchor.element.tabIndex).toBe(0);
      anchor.element.focus();
      expect(document.activeElement).toBe(anchor.element);
      await clickNativeLink(anchor);
      expect(localStorage.getItem(storageKey)).toBe(base);
    }
    expect(writeText).not.toHaveBeenCalled();
    expect(popup).not.toHaveBeenCalled();
    expect(fetch).not.toHaveBeenCalled();
  });

  it("restores the existing key and saves finished edits even when closing before change", async () => {
    const original = "https://bot.example/old";
    localStorage.setItem(storageKey, original);
    const { open, dialog } = await openInstallDialog();
    const address = dialog.get<HTMLInputElement>("#install-webui-address");
    expect(address.element.value).toBe(original);
    const base = "https://bot.example:8443/proxy/ui";
    await address.setValue(`${base}/?token=private#/settings`);
    expect(localStorage.getItem(storageKey)).toBe(base);

    await dialog.get('[aria-label="close"]').trigger("click");
    const reopened = await open();
    expect(reopened.get<HTMLInputElement>("#install-webui-address").element.value).toBe(base);
    const edited = "http://localhost:6185/new/prefix";
    await typeAddress(reopened, `${edited}/?token=private#fragment`);
    expect(localStorage.getItem(storageKey)).toBe(base);
    await reopened.get('[aria-label="close"]').trigger("click");
    expect(localStorage.getItem(storageKey)).toBe(edited);
    const next = await open();
    expect(next.get<HTMLInputElement>("#install-webui-address").element.value).toBe(edited);
    expect(next.get('section[aria-label="WebUI"] a').attributes("href")).toContain(
      `${edited}/#/extension/plugins?`,
    );
  });

  it("preserves the saved address during invalid edits and forgets a committed empty field", async () => {
    const base = "https://bot.example/ui";
    localStorage.setItem(storageKey, base);
    const { open, dialog } = await openInstallDialog();
    await typeAddress(dialog, "");
    await typeAddress(dialog, "https://user");
    expect(localStorage.getItem(storageKey)).toBe(base);
    const address = dialog.get("#install-webui-address");
    for (const invalid of ["localhost:bad", "https://user:password@bot.example"]) {
      await address.setValue(invalid);
      expect(dialog.get('[role="alert"]').text()).toContain("请输入");
      expect(dialog.find('section[aria-label="WebUI"] a[href]').exists()).toBe(false);
      expect(dialog.findAll("a[href]")).toHaveLength(2);
      expect(localStorage.getItem(storageKey)).toBe(base);
    }
    await dialog.get('[aria-label="close"]').trigger("click");
    const reopened = await open();
    const restored = reopened.get<HTMLInputElement>("#install-webui-address");
    expect(restored.element.value).toBe(base);
    await restored.setValue("");
    expect(localStorage.getItem(storageKey)).toBeNull();
    await reopened.get('[aria-label="close"]').trigger("click");
    expect((await open()).get<HTMLInputElement>("#install-webui-address").element.value).toBe("");
  });

  it.each(["blocked", "read-only"])("opens WebUI with %s storage", async (mode) => {
    const denied = () => {
      throw new DOMException("Storage blocked", "SecurityError");
    };
    localStorage.setItem(storageKey, "not a URL");
    if (mode === "blocked") vi.spyOn(Storage.prototype, "getItem").mockImplementation(denied);
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(denied);
    const { open, dialog } = await openInstallDialog();
    expect(dialog.get<HTMLInputElement>("#install-webui-address").element.value).toBe("");
    const base = "http://localhost:6185/proxy";
    await typeAddress(dialog, `${base}/`);
    const anchor = dialog.get<HTMLAnchorElement>('section[aria-label="WebUI"] a[href]');
    expect(anchor.element.href).toContain(`${base}/#/extension/plugins?`);
    await clickNativeLink(anchor);
    expect(dialog.get('[role="status"]').text()).toContain("仍可打开 WebUI");
    await dialog.get('[aria-label="close"]').trigger("click");
    expect((await open()).get<HTMLInputElement>("#install-webui-address").element.value).toBe(base);
  });

  it("clears the saved WebUI address when using the input clear action", async () => {
    const base = "https://bot.example/ui";
    localStorage.setItem(storageKey, base);
    const { open, dialog } = await openInstallDialog();
    const clearTrigger = dialog.get(".n-base-clear__clear");
    await clearTrigger.trigger("click");
    await flushPromises();

    expect(dialog.get<HTMLInputElement>("#install-webui-address").element.value).toBe("");
    expect(localStorage.getItem(storageKey)).toBeNull();
    await dialog.get('[aria-label="close"]').trigger("click");
    expect((await open()).get<HTMLInputElement>("#install-webui-address").element.value).toBe("");
  });
});
