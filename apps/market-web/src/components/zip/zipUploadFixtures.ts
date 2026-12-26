import { strToU8, zipSync } from "fflate";
import { flushPromises, type VueWrapper } from "@vue/test-utils";
import type { ZipPrecheckReport } from "@/schemas/artifacts";

export function zipFile(extra = "", filename = "demo.zip") {
  const metadata = "name: astrbot_plugin_demo\ndesc: Demo\nversion: 1.0.1\nauthor: Alice\n" + extra;
  const data = zipSync({ "metadata.yaml": strToU8(metadata), "main.py": strToU8("print(1)") });
  return new File([data.slice()], filename, { type: "application/zip" });
}

export async function chooseZip(wrapper: Pick<VueWrapper, "get">, file = zipFile()) {
  const input = wrapper.get('input[type="file"]');
  Object.defineProperty(input.element, "files", { value: [file], configurable: true });
  await input.trigger("change");
  await flushPromises();
  return file;
}

export async function clickUpload(
  wrapper: Pick<VueWrapper, "findAll" | "text">,
  label = "提交 ZIP",
) {
  const button = wrapper.findAll("button").find((node) => node.text().includes(label));
  if (!button) throw new Error("找不到上传按钮：" + wrapper.text());
  await button.trigger("click");
  await flushPromises();
}

export const diagnostics: Pick<ZipPrecheckReport, "issues" | "structure"> = {
  issues: [
    {
      code: "metadata_author_mismatch",
      category: "metadata",
      severity: "error",
      message: "服务端作者不匹配",
      field: "author",
      path: "metadata.yaml",
      hint: "请核对登记作者",
    },
  ],
  structure: {
    file_count: 7,
    unpacked_bytes: 4096,
    metadata_file: "metadata.yaml",
    has_root_main_py: true,
    detected_wrapper_dir: null,
    redundant_entries: [],
  },
};
