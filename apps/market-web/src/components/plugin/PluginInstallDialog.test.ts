// @vitest-environment jsdom
import { h } from "vue";
import { DOMWrapper, flushPromises, mount } from "@vue/test-utils";
import { NMessageProvider } from "naive-ui";
import { afterEach, describe, expect, it, onTestFinished, vi } from "vite-plus/test";
import PluginInstallDialog from "./PluginInstallDialog.vue";

const plugin = { author: "饰乐 +&", name: "MiX", repo: "https://github.com/publisher/repository" };
const registryUrl = "https://team.example/registry/plugins.json";

async function openInstallDialog() {
  const host = document.body.appendChild(document.createElement("div"));
  const wrapper = mount(NMessageProvider, {
    attachTo: host,
    global: { stubs: { transition: false } },
    slots: { default: () => h(PluginInstallDialog, { plugin, registryUrl }) },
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

function button(dialog: Pick<DOMWrapper<HTMLElement>, "findAll">, text: string) {
  const match = dialog.findAll("button").find((button) => button.text() === text);
  expect(match, text).toBeDefined();
  return match!;
}

describe("PluginInstallDialog", () => {
  afterEach(() => {
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
    localStorage.clear();
  });

  it("offers native browser navigation and copies each client's actual href without opening or probing it", async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    vi.stubGlobal("navigator", { clipboard: { writeText } });
    const popup = vi.spyOn(window, "open").mockReturnValue(null);
    const fetch = vi.fn();
    vi.stubGlobal("fetch", fetch);
    const { dialog } = await openInstallDialog();
    expect(dialog.get('section[aria-label="Launcher"]').text()).toContain(
      "Core/WebUI 需要 v4.30.0",
    );
    await dialog.get("#install-webui-address").setValue("https://bot.example/ui/");

    for (const name of ["WebUI", "Desktop", "Launcher"]) {
      const anchor = dialog.get<HTMLAnchorElement>(`section[aria-label="${name}"] a[href]`);
      expect(anchor.text()).toContain(`打开 ${name}`);
      expect(anchor.element.tabIndex).toBe(0);
      expect(anchor.attributes("target")).toBeUndefined();
      anchor.element.focus();
      expect(document.activeElement).toBe(anchor.element);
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
      await button(dialog, `复制 ${name} 安装链接`).trigger("click");
      expect(writeText).toHaveBeenLastCalledWith(anchor.attributes("href"));
    }
    expect(popup).not.toHaveBeenCalled();
    expect(fetch).not.toHaveBeenCalled();
  });

  it("remembers only the base on request, restores it on reopening and can forget it", async () => {
    const { open, dialog } = await openInstallDialog();
    const base = "http://localhost:6185/team/bot";
    const address = dialog.get<HTMLInputElement>("#install-webui-address");
    await address.setValue(`${base}/?token=private#/extension?session=private`);
    expect(localStorage.length).toBe(0);
    expect(dialog.get('section[aria-label="WebUI"] a').attributes("href")).toMatch(
      `${base}/#/extension/plugins?`,
    );
    await button(dialog, "记住地址").trigger("click");
    expect(localStorage.length).toBe(1);
    expect(localStorage.getItem(localStorage.key(0)!)).toBe(base);
    expect(address.element.value).toBe(base);
    await dialog.get('[aria-label="close"]').trigger("click");
    const reopened = await open();
    expect(reopened.get<HTMLInputElement>("#install-webui-address").element.value).toBe(base);
    await button(reopened, "忘记地址").trigger("click");
    expect(localStorage.length).toBe(0);
    await reopened.get('[aria-label="close"]').trigger("click");
    expect((await open()).get<HTMLInputElement>("#install-webui-address").element.value).toBe("");
  });

  it("rejects credentials and still accepts manual input when storage is blocked", async () => {
    const blocked = () => {
      throw new DOMException("Storage blocked", "SecurityError");
    };
    vi.spyOn(Storage.prototype, "getItem").mockImplementation(blocked);
    const write = vi.spyOn(Storage.prototype, "setItem").mockImplementation(blocked);
    const { dialog } = await openInstallDialog();
    expect(dialog.text()).toContain("无法读取");
    const address = dialog.get("#install-webui-address");
    await address.setValue("https://user:password@bot.example");
    expect(dialog.find('section[aria-label="WebUI"] a').exists()).toBe(false);
    expect(button(dialog, "记住地址").element.disabled).toBe(true);
    expect(button(dialog, "复制 WebUI 安装链接").element.disabled).toBe(true);
    expect(write).not.toHaveBeenCalled();
    await address.setValue("http://localhost:6185/proxy/");
    await button(dialog, "记住地址").trigger("click");
    expect(dialog.text()).toContain("仍可手动输入");
    const webUiLink = dialog.get<HTMLAnchorElement>('section[aria-label="WebUI"] a');
    const url = new URL(webUiLink.element.href);
    expect(url.origin + url.pathname).toBe("http://localhost:6185/proxy/");
    expect(url.hash).toContain("#/extension/plugins?");
  });

  it("selects a manually copyable link if the clipboard refuses the write", async () => {
    vi.stubGlobal("navigator", {
      clipboard: { writeText: vi.fn().mockRejectedValue(new Error("denied")) },
    });
    const { dialog } = await openInstallDialog();
    await button(dialog, "复制 Desktop 安装链接").trigger("click");
    await flushPromises();
    const field = dialog.get<HTMLInputElement>("input[readonly]").element;
    expect(field.value).toBe(dialog.get('a[href^="astrbot://"]').attributes("href"));
    expect(document.activeElement).toBe(field);
    expect(field.selectionEnd! - field.selectionStart!).toBe(field.value.length);
  });
});
