// @vitest-environment jsdom

import { flushPromises, mount } from "@vue/test-utils";
import { strToU8, zipSync } from "fflate";
import { afterEach, describe, expect, it, vi } from "vite-plus/test";
import { precheckZipPackage } from "@/utils/zipPluginPrecheck";
import type { ZipPrecheckReport } from "@/schemas/artifacts";
import ZipPackageUploadCard from "./ZipPackageUploadCard.vue";

const metadata =
  'name: astrbot_plugin_example\ndesc: Example\nversion: 1.2.3\nauthor: Alice\ntags: ["A,B"]\n# keep\next: 900719925474099312345\n';
const apply = "应用修改并重新打包 ZIP";
const download = "下载修正版 ZIP";
const submit = "提交 ZIP";

function plugin(raw = metadata, prefix = "", name = "plugin.zip") {
  const data = zipSync({
    [prefix + "metadata.yml"]: strToU8(raw),
    [prefix + "main.py"]: strToU8("print(1)"),
  });
  return new File([data.slice()], name, { type: "application/zip" });
}

const mounted: Array<() => void> = [];
afterEach(() => {
  for (const unmount of mounted.splice(0)) unmount();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

function card(serverPrecheck?: (file: File) => Promise<ZipPrecheckReport>, maxPluginTags = 20) {
  const wrapper = mount(ZipPackageUploadCard, {
    props: { mode: "create-zip", serverPrecheck, maxPluginTags },
    attachTo: document.body,
  });
  mounted.push(() => wrapper.unmount());
  function button(label: string) {
    const found = wrapper.findAll("button").find((b) => b.text().includes(label));
    if (!found) throw new Error("找不到按钮：" + label + "：" + wrapper.text());
    return found;
  }
  async function click(label: string) {
    await button(label).trigger("click");
    await flushPromises();
  }
  async function drop(file: File) {
    await wrapper
      .get(".zip-upload-card__dropzone")
      .trigger("drop", { dataTransfer: { files: [file] } });
    await flushPromises();
  }
  async function choose(file: File) {
    const input = wrapper.get('input[type="file"]');
    Object.defineProperty(input.element, "files", { value: [file], configurable: true });
    await input.trigger("change");
    await flushPromises();
  }
  const version = () => wrapper.get<HTMLInputElement>('input[placeholder="version"]');
  const source = () => wrapper.get<HTMLTextAreaElement>(".zip-upload-card__editor textarea");
  return { wrapper, button, click, drop, choose, version, source };
}

describe("ZipPackageUploadCard", () => {
  it("keeps controlled inputs and YAML in sync, locks stale files and submits the actual rewrite", async () => {
    const { wrapper, button, click, choose, version, source } = card();
    const input = plugin();
    await choose(input);
    expect(button(download).element.disabled).toBe(true);
    expect(button(submit).element.disabled).toBe(false);
    await click("在线编辑");
    await version().setValue("2.0.0");
    await version().setValue("2.0.0rc1");
    expect(version().element.value).toBe("2.0.0rc1");
    expect(wrapper.text()).toContain("请先点击" + apply);
    expect(button(submit).element.disabled).toBe(true);
    await click(submit);
    expect(wrapper.emitted("submit")).toBeUndefined();
    await click("原始 YAML");
    expect(source().element.value).toContain("version: 2.0.0rc1");
    expect(source().element.value).toContain('tags: ["A,B"]');
    expect(source().element.value).toContain("# keep\next: 900719925474099312345");
    await source().setValue("name: [");
    await click("结构化表单");
    expect(wrapper.text()).toContain("请先修复 YAML");
    expect(button(apply).element.disabled).toBe(true);
    await source().setValue(metadata.replace("1.2.3", "3.0.0"));
    await click("结构化表单");
    expect(version().element.value).toBe("3.0.0");
    expect(wrapper.text()).toContain("A,B");
    await click(apply);
    const saved = wrapper.emitted<[File]>("fileUpdated")![1][0];
    expect(saved).not.toBe(input);
    expect((await precheckZipPackage(saved, { hostingMode: "zip" })).metadata).toMatchObject({
      version: "3.0.0",
      tags: ["A,B"],
    });
    expect(button(download).element.disabled).toBe(false);
    await click(submit);
    expect(wrapper.emitted("submit")?.[0][0]).toBe(saved);
    await version().setValue("1.2.3-foo");
    expect(button(download).element.disabled).toBe(true);
    expect(button(submit).element.disabled).toBe(true);
    await click(apply);
    expect(wrapper.text()).toContain("version_invalid");
    expect(button(download).element.disabled).toBe(true);
  });

  it("keeps category and tag controls synchronized without splitting comma labels", async () => {
    if (!HTMLElement.prototype.scrollTo) {
      Object.defineProperty(HTMLElement.prototype, "scrollTo", {
        value: vi.fn(),
        configurable: true,
      });
      mounted.push(() => Reflect.deleteProperty(HTMLElement.prototype, "scrollTo"));
    }
    vi.stubGlobal("matchMedia", () => ({
      matches: false,
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
    }));
    const { wrapper, click, drop, source } = card();
    await drop(plugin());
    await click("在线编辑");
    const select = wrapper.get(".n-base-selection");
    await select.trigger("keydown", { key: "ArrowDown" });
    await flushPromises();
    await select.trigger("keydown", { key: "Enter" });
    expect(select.text()).toContain("utility");
    const tags = wrapper.get(".n-dynamic-tags");
    await tags.get(".n-tag__close").trigger("click");
    await click("原始 YAML");
    expect(source().element.value).not.toContain("tags:");
    expect(source().element.value).toContain("category: utility");
    await click("结构化表单");
    await wrapper.get(".n-dynamic-tags button").trigger("click");
    const input = wrapper.get(".n-dynamic-tags input");
    await input.setValue("C,D");
    await input.trigger("keydown", { key: "Enter" });
    await click(apply);
    const saved = wrapper.emitted<[File]>("fileUpdated")![1][0];
    expect((await precheckZipPackage(saved, { hostingMode: "zip" })).metadata).toMatchObject({
      category: "utility",
      tags: ["C,D"],
    });
  });

  it.each(["name: [", metadata + "name: repeated", metadata + "a: &a 1\nb: *a"])(
    "opens invalid metadata in the source editor for repair: %s",
    async (raw) => {
      const { button, click, drop, source, version } = card();
      await drop(plugin(raw));
      expect(source().element.value).toBe(raw);
      expect(button(download).element.disabled).toBe(true);
      await source().setValue(metadata);
      await click(apply);
      await click("结构化表单");
      expect(version().element.value).toBe("1.2.3");
      expect(button(download).element.disabled).toBe(false);
    },
  );

  it("flattens without editor input, reloads metadata.yml and downloads only the valid new file", async () => {
    const { wrapper, button, click, drop, version } = card();
    await drop(plugin(metadata, "outer/", "a/b\\c\t.ZIP"));
    expect(button(download).element.disabled).toBe(true);
    await click("一键平铺根目录");
    expect(wrapper.emitted("resetIdempotencyKey")).toHaveLength(2);
    const saved = wrapper.emitted<[File]>("fileUpdated")![1][0];
    const report = await precheckZipPackage(saved, { hostingMode: "zip" });
    expect(report.structure.metadata_file).toBe("metadata.yml");
    expect(report.metadata_raw_text).toBe(metadata);
    await click("在线编辑");
    expect(version().element.value).toBe("1.2.3");
    const createObjectURL = vi.fn(() => "blob:result");
    const revokeObjectURL = vi.fn();
    vi.stubGlobal(
      "URL",
      class extends URL {
        static createObjectURL = createObjectURL;
        static revokeObjectURL = revokeObjectURL;
      },
    );
    const anchorClick = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
    vi.useFakeTimers({ toFake: ["setTimeout"] });
    await button(download).trigger("click");
    expect(createObjectURL).toHaveBeenCalledWith(saved);
    expect(anchorClick.mock.instances[0]).toMatchObject({ download: "abc.zip" });
    expect(revokeObjectURL).not.toHaveBeenCalled();
    vi.advanceTimersByTime(1100);
    expect(revokeObjectURL).toHaveBeenCalledWith("blob:result");
    vi.useRealTimers();
    await drop(plugin());
    expect(button(download).element.disabled).toBe(true);
  });

  it("ignores overlapping drops and discards a late result after the upload target changes", async () => {
    const { wrapper, drop, choose, click, version } = card();
    const first = plugin(metadata, "", "first.zip");
    const gate = Promise.withResolvers<ArrayBuffer>();
    const bytes = await first.arrayBuffer();
    vi.spyOn(first, "arrayBuffer").mockReturnValue(gate.promise);
    await drop(first);
    const second = plugin(metadata.replace("1.2.3", "2.2.2"), "", "second.zip");
    await drop(second);
    await choose(second);
    expect(wrapper.text()).toContain("first.zip");
    expect(wrapper.emitted("fileUpdated")).toBeUndefined();
    await wrapper.setProps({ pluginId: "other" });
    await drop(second);
    gate.resolve(bytes);
    await flushPromises();
    expect(wrapper.emitted("fileUpdated")).toEqual([[second]]);
    await click("在线编辑");
    expect(version().element.value).toBe("2.2.2");
    for (const props of [{ disabled: true }, { disabled: false, submitting: true }]) {
      await wrapper.setProps(props);
      await drop(first);
      await choose(first);
      expect(wrapper.emitted("fileUpdated")).toHaveLength(1);
    }
  });

  it("discards a rewrite completed after switching targets", async () => {
    const { wrapper, drop, click, version, button } = card();
    const old = plugin();
    const bytes = await old.arrayBuffer();
    await drop(old);
    await click("在线编辑");
    await version().setValue("2.0.0");
    const gate = Promise.withResolvers<ArrayBuffer>();
    vi.spyOn(old, "arrayBuffer").mockReturnValueOnce(gate.promise);
    await click(apply);
    await wrapper.setProps({ pluginId: "next" });
    const current = plugin(metadata, "", "next.zip");
    await drop(current);
    gate.resolve(bytes);
    await flushPromises();
    expect(wrapper.emitted("fileUpdated")).toEqual([[old], [current]]);
    expect(wrapper.emitted("resetIdempotencyKey")).toHaveLength(2);
    expect(button(download).element.disabled).toBe(true);
    await click(submit);
    expect(wrapper.emitted("submit")?.[0][0]).toBe(current);
  });

  it("keeps edits made during server review and never submits a different or dirty file", async () => {
    const gate = Promise.withResolvers<ZipPrecheckReport>();
    const review = vi.fn(() => gate.promise);
    const { wrapper, drop, click, version, button } = card(review);
    const original = plugin();
    await drop(original);
    await click("在线编辑");
    await click(submit);
    expect(review).toHaveBeenCalledWith(original);
    await drop(plugin(metadata, "", "ignored.zip"));
    await version().setValue("4.0.0");
    gate.resolve(await precheckZipPackage(original, { hostingMode: "zip" }));
    await flushPromises();
    expect(version().element.value).toBe("4.0.0");
    expect(button(submit).element.disabled).toBe(true);
    expect(wrapper.emitted("fileUpdated")).toEqual([[original]]);
    expect(wrapper.emitted("submit")).toBeUndefined();
  });

  it("keeps a tag-count warning non-blocking for ZIP submission", async () => {
    const { wrapper, choose, click, button } = card(undefined, 1);
    const input = plugin(metadata.replace('tags: ["A,B"]', 'tags: ["A", "B"]'));
    await choose(input);
    expect(wrapper.text()).toContain("metadata_tags_warning");
    expect(button(submit).element.disabled).toBe(false);
    await click(submit);
    expect(wrapper.emitted("submit")?.[0][0]).toBe(input);
  });

  it("discards a stale service response instead of submitting the new selection", async () => {
    const gate = Promise.withResolvers<ZipPrecheckReport>();
    const { wrapper, drop, click } = card(() => gate.promise);
    const original = plugin();
    await drop(original);
    await click(submit);
    await wrapper.setProps({ pluginId: "next" });
    await drop(plugin("bad: [", "", "next.zip"));
    gate.resolve(await precheckZipPackage(original, { hostingMode: "zip" }));
    await flushPromises();
    expect(wrapper.text()).toContain("metadata_invalid");
    expect(wrapper.emitted("submit")).toBeUndefined();
  });
});
