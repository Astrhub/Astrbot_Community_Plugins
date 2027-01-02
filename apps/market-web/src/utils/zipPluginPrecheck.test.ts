import { Inflate, strFromU8, strToU8, unzipSync, zipSync, Zip, ZipPassThrough } from "fflate";
import { afterEach, describe, expect, it, vi } from "vite-plus/test";
import {
  flattenZipWrapper,
  precheckZipPackage,
  rewriteZipMetadata,
  updateZipMetadata,
  parseZipMetadataDraft,
  ZIP_PLUGIN_CATEGORIES,
  type ZipPrecheckOptions,
} from "./zipPluginPrecheck";

const options = { hostingMode: "zip" } as const;
const metadata =
  "name: astrbot_plugin_example\ndesc: Example plugin\nversion: 1.2.3\nauthor: Alice\n";
const main = "print('ok')\n";
const base = { "metadata.yaml": metadata, "main.py": main };

type Entries = Record<string, string | Uint8Array>;

function pack(entries: Entries, level: 0 | 6 = 6) {
  return zipSync(
    Object.fromEntries(
      Object.entries(entries).map(([path, value]) => [
        path,
        typeof value === "string" ? strToU8(value) : value,
      ]),
    ),
    { level },
  );
}

function file(bytes: Uint8Array) {
  return new File([bytes.slice()], "plugin.zip", { type: "application/zip" });
}

async function check(raw: string, settings: ZipPrecheckOptions = options) {
  return precheckZipPackage(file(pack({ ...base, "metadata.yaml": raw })), settings);
}

async function unpack(input: File) {
  return unzipSync(new Uint8Array(await input.arrayBuffer()));
}

function mutate(
  change: (view: DataView, central: number, local: number) => void,
  entries: Entries = base,
) {
  const bytes = pack(entries);
  const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.length);
  const central = view.getUint32(bytes.length - 6, true);
  change(view, central, view.getUint32(central + 42, true));
  return file(bytes);
}

async function rejectArchive(input: File, code: string, limits: ZipPrecheckOptions = {}) {
  const settings = { ...options, ...limits };
  const report = await precheckZipPackage(input, settings);
  expect(report.valid).toBe(false);
  expect(report.issues[0]?.code).toBe(code);
  await expect(rewriteZipMetadata(input, metadata, settings)).rejects.toMatchObject({
    problem: { code },
  });
  await expect(flattenZipWrapper(input, settings)).rejects.toMatchObject({ problem: { code } });
}

afterEach(() => {
  vi.restoreAllMocks();
});

describe("ZIP directory and extraction budgets", () => {
  it("rejects unsafe central records before inflating a single entry", async () => {
    const push = vi.spyOn(Inflate.prototype, "push");
    await rejectArchive(
      mutate((v, c) => v.setUint32(c + 24, 9 * 1024 * 1024, true)),
      "file_too_large",
    );
    await rejectArchive(
      mutate((v, c) => v.setUint32(c + 24, 1024 * 1024 + 1, true)),
      "metadata_too_large",
    );
    await rejectArchive(
      mutate((v, c) => v.setUint32(c + 24, 2, true)),
      "zip_size_mismatch",
    );
    await rejectArchive(
      mutate((v, c) => v.setUint16(c + 8, 1, true)),
      "encrypted_entry",
    );
    await rejectArchive(
      mutate((v, c) => v.setUint16(c + 40, 0xa1ff, true)),
      "symlink_not_allowed",
    );
    await rejectArchive(
      mutate((v, c) => v.setUint16(c + 10, 12, true)),
      "unsupported_compression",
    );
    await rejectArchive(
      mutate((v, c) => v.setUint32(c + 42, 0xffffffff, true)),
      "invalid_zip",
    );
    await rejectArchive(
      mutate((v, c) => v.setUint16(c + 28, 65535, true)),
      "invalid_zip",
    );
    await rejectArchive(file(strToU8("not zip")), "invalid_zip");
    await rejectArchive(
      file(pack({ ...base, "data.dat": new Uint8Array(100000) })),
      "zip_bomb_suspected",
    );
    await rejectArchive(file(pack(base)), "too_many_files", { maxFiles: 1 });
    await rejectArchive(file(pack(base)), "archive_unpacked_too_large", {
      maxUnpackedBytes: metadata.length,
    });
    const dirs = Object.fromEntries(Array.from({ length: 257 }, (_, i) => [i + "/", ""]));
    await rejectArchive(file(pack({ ...dirs, "main.py": main })), "too_many_files", {
      maxFiles: 1,
    });
    expect(push).not.toHaveBeenCalled();
  });

  it("checks data descriptors from a streaming ZIP before accepting the bytes", async () => {
    const chunks: BlobPart[] = [];
    const zip = new Zip((error, chunk) => {
      if (error) throw error;
      chunks.push(chunk.slice());
    });
    for (const [name, text] of Object.entries(base)) {
      const entry = new ZipPassThrough(name);
      zip.add(entry);
      entry.push(strToU8(text), true);
    }
    zip.end();
    const input = new File(chunks, "stream.zip");
    expect((await precheckZipPackage(input, options)).valid).toBe(true);
    const bytes = new Uint8Array(await input.arrayBuffer());
    const view = new DataView(bytes.buffer);
    const central = view.getUint32(bytes.length - 6, true);
    view.setUint32(central - 4, 0, true);
    await rejectArchive(file(bytes), "zip_size_mismatch");
  });

  it("never buffers an oversized input, even on direct rewrite or flatten", async () => {
    const input = file(pack(base));
    const read = vi.spyOn(input, "arrayBuffer");
    await rejectArchive(input, "archive_too_large", { maxUploadBytes: input.size - 1 });
    expect(read).not.toHaveBeenCalled();
  });

  it("detects byte-identical duplicate names in the raw directory and rejects ancestor conflicts in either order", async () => {
    const push = vi.spyOn(Inflate.prototype, "push");
    const duplicate = mutate(
      (v, c, local) => {
        v.setUint8(c + 46, 98);
        v.setUint8(local + 30, 98);
      },
      { a: "first", b: "second" },
    );
    await rejectArchive(duplicate, "duplicate_path");
    for (const [a, b] of [
      ["a", "A"],
      ["a", "./a"],
      ["é", "e\u0301"],
      ["STRASSE", "Straße"],
      ["a/", "a"],
      ["a", "A/b"],
      ["A/b", "a"],
      ["a/", "A/"],
    ]) {
      await rejectArchive(file(pack({ [a]: "", [b]: "" })), "duplicate_path");
    }
    for (const name of [
      "/a",
      "../b",
      "a/../b",
      "C:foo",
      "C:/foo",
      "a/D:foo",
      "a\\b",
      "a\0b",
      "./",
    ]) {
      await rejectArchive(file(pack({ ...base, [name]: "" })), "path_traversal");
    }
    expect(push).not.toHaveBeenCalled();
  });

  it("rejects forged actual lengths and CRC even when both headers agree", async () => {
    for (const size of [0, metadata.length - 1, metadata.length + 1]) {
      const input = mutate((v, c, l) => {
        v.setUint32(c + 24, size, true);
        v.setUint32(l + 22, size, true);
        v.setUint32(c + 16, 0, true);
        v.setUint32(l + 14, 0, true);
      });
      await rejectArchive(input, "zip_size_mismatch");
    }
    await rejectArchive(
      mutate((v, c, l) => {
        v.setUint32(c + 16, 0, true);
        v.setUint32(l + 14, 0, true);
      }),
      "zip_read_failed",
    );
    for (const name of ["native.so", ".gitmodules", "pointer.dat"]) {
      const code =
        name === "native.so"
          ? "native_binary_not_supported"
          : name === ".gitmodules"
            ? "submodule_not_supported"
            : "git_lfs_not_supported";
      await rejectArchive(
        file(
          pack({
            [name]: name === "pointer.dat" ? "version https://git-lfs.github.com/spec/v1" : "",
            ...base,
          }),
        ),
        code,
      );
    }
  });
});

describe("ZIP structure and repacking", () => {
  it("uses normalized paths everywhere and preserves stored and streamed bytes", async () => {
    const data = new Uint8Array(70000);
    crypto.getRandomValues(data.subarray(0, 60000));
    for (const level of [0, 6] as const) {
      const input = file(
        pack(
          {
            "./metadata.yaml": metadata,
            "./main.py": main,
            "d//e\u0301/data.dat": data,
            "d/": "",
            "__MACOSX/._main.py": "junk",
            ".DS_Store": "finder",
          },
          level,
        ),
      );
      const report = await precheckZipPackage(input, options);
      expect(report.valid).toBe(true);
      expect(report.structure).toMatchObject({
        file_count: 5,
        metadata_file: "metadata.yaml",
        has_root_main_py: true,
        redundant_entries: ["__MACOSX/", ".DS_Store"],
      });
      expect(report.issues.map((i) => i.code)).toEqual(["redundant_archive_entry"]);
      const result = await rewriteZipMetadata(input, metadata.replace("1.2.3", "2.0.0"), options);
      expect(result.report.metadata?.version).toBe("2.0.0");
      const output = await unpack(result.file);
      expect(output["d/é/data.dat"].length).toBe(data.length);
      expect(output["d/é/data.dat"].every((b, i) => data[i] === b)).toBe(true);
      expect(strFromU8(output["main.py"])).toBe(main);
      expect(strFromU8(output[".DS_Store"])).toBe("finder");
      expect(strFromU8(output["__MACOSX/._main.py"])).toBe("junk");
    }
  });

  it("flattens without a draft and preserves metadata.yml including BOM, comments and line endings", async () => {
    const raw = strToU8("\uFEFF# comment\r\n" + metadata.replaceAll("\n", "\r\n"));
    const entries = {
      "pkg/": "",
      "pkg/metadata.yml": raw,
      "pkg/main.py": main,
      "pkg/data.dat": new Uint8Array([0, 1, 2, 255]),
      "__MACOSX/._file": "junk",
      "other/.DS_Store": "finder",
    };
    const input = file(pack(entries));
    expect((await precheckZipPackage(input, options)).structure.detected_wrapper_dir).toBe("pkg");
    const result = await flattenZipWrapper(input, options);
    expect(result.idempotencyKeyReset).toBe(true);
    expect(result.report.valid).toBe(true);
    expect(result.report.structure.metadata_file).toBe("metadata.yml");
    const output = await unpack(result.file);
    expect(output["metadata.yml"]).toEqual(raw);
    expect(output["metadata.yaml"]).toBeUndefined();
    expect(output["data.dat"]).toEqual(entries["pkg/data.dat"]);
    expect(strFromU8(output["other/.DS_Store"])).toBe("finder");
    const conflict = file(pack({ ...entries, "pkg/other/.DS_Store": "different" }));
    await expect(flattenZipWrapper(conflict, options)).rejects.toMatchObject({
      problem: { code: "duplicate_path" },
    });
    await expect(flattenZipWrapper(file(pack(base)), options)).rejects.toThrow("没有可平铺");
  });

  it("checks root files and aligns main.py non-empty byte check with backend", async () => {
    const cases: [Entries, string][] = [
      [{ "main.py": main }, "metadata_missing"],
      [{ "metadata.yaml": metadata }, "entrypoint_missing"],
      [{ ...base, "metadata.yml": metadata }, "metadata_ambiguous"],
      [{ ...base, "main.py": "" }, "entrypoint_empty"],
    ];
    for (const [entries, code] of cases)
      expect(
        (await precheckZipPackage(file(pack(entries)), options)).issues.map((i) => i.code),
      ).toContain(code);
    for (const nonEmpty of [
      "\uFEFF# comment\n  # comment\n",
      "  \r\n",
      new Uint8Array([0x23, 0xff]),
    ]) {
      const input = file(pack({ ...base, "main.py": nonEmpty }));
      expect((await precheckZipPackage(input, options)).valid).toBe(true);
    }
  });
});

describe("metadata contract", () => {
  it.each([
    "v1.2.3",
    "1.2.3rc1",
    "1.2.3a1",
    "1.2.3b2",
    "1.2.3.post1",
    "1.2.3.dev1",
    "1.0rc1.post2.dev3",
  ])("accepts PEP 440 version %s", async (version) => {
    expect((await check(metadata.replace("1.2.3", version))).valid).toBe(true);
  });

  it("keeps release syntax independent of CDN path safety", async () => {
    for (const version of ["1!2.0.0", "1.2.3+local"])
      expect((await check(metadata.replace("1.2.3", version))).issues.map((i) => i.code)).toEqual([
        "version_path_unsafe",
      ]);
    expect((await check(metadata.replace("1.2.3", "1.2.3-foo"))).issues.map((i) => i.code)).toEqual(
      ["version_invalid"],
    );
  });

  it("compares repository identities and validates raw HTTPS fields", async () => {
    const git = { hostingMode: "git", expectedRepo: "https://github.com/a/b" } as const;
    expect((await check(metadata + "repo: https://www.GitHub.com/A/B.git/", git)).valid).toBe(true);
    expect((await check(metadata + "repo: https://github.com/a/c", git)).issues[0].code).toBe(
      "metadata_repo_mismatch",
    );
    for (const url of [
      "https://",
      "https:///bad",
      "https://a:0",
      "https://a:99999",
      "https://a\\b",
      "https://a b",
      "https://a\t",
      "http://example.org",
    ]) {
      const value = JSON.stringify(url);
      expect(
        (await check(metadata + "repo: " + value + "\nsocial_link: " + value)).issues.map(
          (i) => i.code,
        ),
      ).toEqual(["metadata_repo_invalid_hint", "metadata_social_link_invalid"]);
    }
    for (const repo of ["null", "''", "https://example.org/"])
      expect((await check(metadata + "repo: " + repo)).issues).toEqual([]);
  });

  it("downgrades tag-count overflow to a warning while retaining strict tag shape errors", async () => {
    const overLimit = await check(metadata + 'tags: ["one", "two", "three"]\n', {
      ...options,
      maxPluginTags: 2,
    });
    expect(overLimit.valid).toBe(true);
    expect(overLimit.issues).toEqual([
      expect.objectContaining({
        code: "metadata_tags_warning",
        severity: "warning",
        category: "metadata",
        field: "tags",
        message: "插件标签超过建议上限 2 个，不阻断发布",
      }),
    ]);

    for (const tags of ["[]", "{}", '["ok", 1]', '["ok", "  "]']) {
      const report = await check(metadata + "tags: " + tags + "\n", {
        ...options,
        maxPluginTags: 2,
      });
      expect(report.valid).toBe(false);
      expect(report.issues).toEqual([
        expect.objectContaining({
          code: "metadata_tags_invalid",
          severity: "error",
          category: "metadata",
          field: "tags",
        }),
      ]);
    }
  });

  it("counts author code points and checks raw controls and identity", async () => {
    const author = "𠮷".repeat(120);
    expect((await check(metadata.replace("Alice", author))).valid).toBe(true);
    expect((await check(metadata.replace("Alice", author + "x"))).issues[0].code).toBe(
      "metadata_author_too_large",
    );
    expect((await check(metadata.replace("Alice", '"Alice\\t"'))).issues[0].code).toBe(
      "plugin_author_invalid",
    );
    const report = await check(metadata + "display_name: yes\ntags: []", {
      ...options,
      expectedName: "other",
      expectedAuthor: "Bob",
    });
    expect(report.issues.map((i) => i.code)).toEqual([
      "plugin_identity_mismatch",
      "plugin_identity_mismatch",
      "metadata_field_type_invalid",
      "metadata_tags_invalid",
    ]);
  });

  it("reports exact alias and duplicate positions and bounds extension values", async () => {
    const merge = (await check(metadata + "defaults: &d {x: 1}\nextra: {<<: *d}\n")).issues[0];
    expect(merge.code).toBe("metadata_alias_not_allowed");
    const alias = (await check(metadata + "original: &a 1\ncopy: *a\n")).issues[0];
    expect(alias.code).toBe("metadata_alias_not_allowed");
    expect(alias.message).toContain("第 6 行，第 7 列");
    const duplicate = (await check(metadata + "name: conflict")).issues[0];
    expect(duplicate.message).toContain("第 5 行，第 1 列");
    for (const ext of [
      ".NaN",
      ".inf",
      "-.Inf",
      "!!binary AQID",
      "!!set {a: null}",
      "!unknown abc",
      "[".repeat(32) + "0" + "]".repeat(32),
    ]) {
      expect((await check(metadata + "extra: " + ext)).issues[0]?.code).toBe("metadata_invalid");
    }
    expect((await check(metadata + "extra: " + "[".repeat(31) + "0" + "]".repeat(31))).valid).toBe(
      true,
    );
  });

  it("validates ViewSpec defaults, target actions, duplicates, unknown fields and categories", async () => {
    const valid =
      "views: [{name: demo}, {name: chat, target: chat_message, actions: [submit]}]\npages: invalid\n";
    for (const id of ZIP_PLUGIN_CATEGORIES)
      expect((await check(metadata + valid + "category: " + id)).issues).toEqual([]);
    const report = await check(
      metadata +
        "pages: [{name: demo, actions: [submit], version: true, extra: 1}, {name: demo, target: bad, title: 2, description: [], actions: [false]}, {}]\ncategory: 42",
    );
    expect(report.valid).toBe(true);
    expect(report.issues.filter((i) => i.field === "pages")).toHaveLength(9);
    expect(report.issues[0].code).toBe("metadata_category_warning");
    expect((await check(metadata + "category: ai_tools")).issues[0].message).toContain(
      "ai_context",
    );
  });

  it("updates only changed fields on the document, without splitting tags or rounding extension values", async () => {
    const raw = metadata + '# keep\next: 900719925474099312345\ntags: ["A,B"]\nshort_desc: short\n';
    const draft = parseZipMetadataDraft(raw);
    expect(updateZipMetadata(raw, draft)).toBe(raw);
    draft.desc = "Updated";
    const result = await rewriteZipMetadata(
      file(pack({ ...base, "data.dat": new Uint8Array([0, 2, 255]), "metadata.yaml": raw })),
      draft,
      options,
    );
    expect(result.report.valid).toBe(true);
    const output = await unpack(result.file);
    expect(output["data.dat"]).toEqual(new Uint8Array([0, 2, 255]));
    const saved = strFromU8(output["metadata.yaml"]);
    expect(saved).toContain("# keep\next: 900719925474099312345");
    expect(saved).toContain('tags: ["A,B"]');
    expect(saved).toContain("desc: Updated");
    const cleared = updateZipMetadata(saved, { ...draft, tags: [], short_desc: "" });
    expect(cleared).not.toContain("tags:");
    expect(cleared).not.toContain("short_desc:");
  });
});
